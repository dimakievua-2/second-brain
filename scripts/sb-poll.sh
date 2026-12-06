#!/usr/bin/env bash
# One check of the task pipeline.
#
# Looks at task branches and their PRs in the private repo, decides whether anything changed, and runs
# Claude headless for at most one task: "/task-plan T-NNN" (new task, new owner comments, new review or
# brief commit) or "/task-execute T-NNN" (label `approved` set by the owner on the planned commit).
# No change -> no Claude run. Started every few minutes by sb-poll-loop.sh.
#
# Trust rules:
# - Claude never gets a GitHub credential. The token lives in a non-exported variable and is handed only
#   to `gh` and to git commands on the poller's own bare mirrors.
# - Claude runs as a separate sandbox user through one root wrapper (CLAUDE_RUNNER=wrapper, sb-claude-run):
#   it cannot read this user's App key, state or mirrors. Without the wrapper (CLAUDE_RUNNER=direct) only
#   plan runs happen, never execute; a broken wrapper blocks the run (fail closed).
# - The poller never runs git inside the checkouts Claude worked in. It builds one commit from their
#   working-tree files in its own mirror (fresh index) and checks the paths there. The checked commit is
#   then sent through the GitHub API (so GitHub signs it) to the task branch only; the remote tree and
#   parent must match the checked ones before the branch moves.
# - Skills, headless settings and these scripts come from `main` checkouts only.
#
# Config: sb-poll.conf.example. State: $SB_STATE_DIR/tasks/T-NNN.json (a cache; GitHub is the source of
# truth, see reconcile()). Logs never contain brief, plan, comment or report text.
# shellcheck disable=SC2016  # single quotes are intended: jq filters and Markdown backticks
set -euo pipefail
umask 077

SB_SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/sb-common.sh
source "${SB_SCRIPTS}/sb-common.sh"
sb_load_conf
sb_require_vars OWNER_LOGIN AGENT_LOGIN AGENT_EMAIL PRIVATE_REPO PUBLIC_REPO
[[ ${CLAUDE_RUNNER} == direct ]] && sb_require_vars CLAUDE_TOKEN_FILE

TASK_BRANCH_RE='^task/(T-[0-9]{3})-[a-z0-9-]+$'
PROTECTED_RE='^(claude/|CLAUDE\.md$|\.github/)'
PUBLIC_FORBIDDEN_RE='(^|/)(private|\.claude|secrets)(/|$)|(^|/)CLAUDE(\.local)?\.md$|(^|/)\.env($|\.)|\.(pem|key|gpg)$|^\.sb-out/|(^|/)\.github/'
PUBLIC_ALLOWED_RE='(^|/)\.env\.example$'
# The headless settings must carry these deny rules (deny wins over any allow, also over the project
# settings.json). Plan runs may not run code; execute runs may run the project's tests and linter (as the
# sandbox user) but still no git, network tools, shells, docker, sudo, or edits to the agent config.
REQUIRED_DENIES_PLAN=('Bash(git *)' 'Bash(uv *)' 'Bash(python *)' 'Bash(python3 *)' 'Bash(sudo *)'
    'Bash(curl *)' 'Bash(gh *)' 'Bash(bash *)' 'Bash(sh *)' 'Read(//proc/**)' 'Read(~/.config/sb-poller/**)')
REQUIRED_DENIES_EXECUTE=('Bash(git *)' 'Bash(sudo *)' 'Bash(curl *)' 'Bash(wget *)' 'Bash(gh *)' 'Bash(bash *)'
    'Bash(sh *)' 'Bash(docker *)' 'Bash(ssh *)' 'Read(//proc/**)' 'Read(~/.config/sb-poller/**)'
    'Edit(.claude/**)' 'Edit(CLAUDE.md)' 'Edit(private/claude/**)')
DEP_FILES_RE='(^|/)(pyproject\.toml|uv\.lock)$'
COMMENT_MAX=3500
MP="${SB_MIRROR}/private.git"
MPUB="${SB_MIRROR}/public.git"
RUN_MARK="${SB_STATE_DIR}/.ran-this-poll"
R="${PRIVATE_REPO}"
ROWNER="${R%%/*}"
TOKEN=""

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
key() { printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_'; }

# ---------------------------------------------------------------- GitHub (token only for these calls)
api() { GH_TOKEN="${TOKEN}" gh api "$@"; }
api_list() { GH_TOKEN="${TOKEN}" gh api --paginate "$1" --jq '.[]' | jq -s '.'; }
api_quiet() { api "$@" >/dev/null 2>&1; }
gitr() { GH_TOKEN="${TOKEN}" sb_git "$@"; } # remote operations, poller-owned repos only
gitm() { sb_git "$@"; }                     # local operations, no token
comment() { # pr file -> "id<TAB>created_at"
    api -X POST "repos/${R}/issues/$1/comments" -F "body=@$2" --jq '[.id, .created_at] | @tsv'
}
label_add() { api_quiet -X POST "repos/${R}/issues/$1/labels" -f "labels[]=$2"; }
label_del() { api_quiet -X DELETE "repos/${R}/issues/$1/labels/$2" || true; }

# ---------------------------------------------------------------- state (JSON in $ST)
state_file() { printf '%s/tasks/%s.json' "${SB_STATE_DIR}" "$1"; }
state_load() { # task branch
    local f
    f="$(state_file "$1")"
    if [[ -f $f ]]; then
        ST="$(<"$f")"
    else
        ST="$(jq -n --arg t "$1" --arg b "$2" '{task: $t, branch: $b, pr: null, phase: "new",
            seen_head: null, plan_sha: null, plan_comment_at: null, agent_heads: [],
            cursors: {issue_comment: 0, review: 0, review_comment: 0}, approved_event_id: null,
            unblock_event_id: null, pending_comment: null, block_reason: null, failures: 0, last_run: null}')"
    fi
}
state_save() {
    local f
    f="$(state_file "$(sget .task)")"
    printf '%s\n' "${ST}" >"$f.tmp"
    mv "$f.tmp" "$f"
}
sget() { jq -r "($1) // empty" <<<"${ST}"; }
sset() { # FILTER [jq args...] -- never pass comment or document text as an argument
    local f=$1 out
    shift
    out="$(jq "$@" "$f" <<<"${ST}")" && [[ -n $out ]] || sb_die "state update failed: $f"
    ST="${out}"
}

task_of() { [[ $1 =~ ${TASK_BRANCH_RE} ]] && printf '%s' "${BASH_REMATCH[1]}"; }
has_label() { [[ " $1 " == *" $2 "* ]]; }

log_ignored_once() { # key sha message
    local f
    f="${SB_STATE_DIR}/ignored/$(key "$1")"
    if [[ -f $f && "$(<"$f")" == "$2" ]]; then return 0; fi
    printf '%s' "$2" >"$f"
    sb_log "ignored $3"
}

# Read a file Claude wrote: only a regular file with one link (no symlink/hardlink to a secret).
safe_read() { # file maxbytes
    [[ -f $1 && ! -L $1 ]] || return 1
    [[ "$(stat -c %h "$1")" == 1 ]] || return 1
    head -c "$2" "$1"
}

# ---------------------------------------------------------------- setup
ensure_mirrors() {
    local m url
    for m in "${MP}" "${MPUB}"; do
        [[ -d $m ]] && continue
        url="${PRIVATE_URL}"
        [[ $m == "${MPUB}" ]] && url="${PUBLIC_URL}"
        gitm init -q --bare "$m"
        gitm -C "$m" remote add origin "${url}"
    done
}

ensure_labels() {
    [[ -f ${SB_STATE_DIR}/labels-ok ]] && return 0
    local spec have
    for spec in approved:0e8a16 done:5319e7 blocked:b60205 needs-architect:fbca04; do
        api_quiet -X POST "repos/${R}/labels" -f "name=${spec%%:*}" -f "color=${spec#*:}" || true
    done
    have="$(api_list "repos/${R}/labels?per_page=100" | jq -r '[.[].name] | join(" ")')" || return 0
    for spec in approved "done" blocked needs-architect; do
        has_label "$have" "$spec" || {
            sb_log "warn: label ${spec} missing in ${R}"
            return 0
        }
    done
    touch "${SB_STATE_DIR}/labels-ok"
}

brief_path() { # task sha -> path of the brief at sha (one per line if several)
    gitm -C "${MP}" ls-tree --name-only "$2" docs/tasks/ |
        grep -E "^docs/tasks/$1-[a-z0-9-]+\.md$" | grep -Ev -- '-(plan|report|review)\.md$' || true
}

brief_text() { # task sha -> content of the brief (empty if none)
    local b
    b="$(brief_path "$1" "$2" | sed -n 1p)"
    if [[ -n $b ]]; then gitm -C "${MP}" show "$2:${b}" 2>/dev/null || true; fi
}

brief_docs_only() { # task sha -> true if the brief says `- **Docs only:** yes` (both spellings accepted)
    grep -Eiq '^[-* ]*docs[ -]only[*: ]+yes' <<<"$(brief_text "$1" "$2")"
}

find_pr() { # branch state(open|closed) -> PR number or empty
    api "repos/${R}/pulls?head=${ROWNER}:$1&state=$2&per_page=10" |
        jq -r --arg b "$1" '[.[] | select(.head.ref == $b)][0].number // empty'
}

ensure_pr() { # task branch head
    [[ -n "$(sget .pr)" ]] && return 0
    local pr brief title
    pr="$(find_pr "$2" open)" || return 1
    if [[ -z $pr ]]; then
        brief="$(brief_path "$1" "$3" | sed -n 1p)"
        title="$(brief_text "$1" "$3" | sed -n '1{s/^#\+ *//;p}' | cut -c1-100)"
        # title and body go through stdin, not argv
        pr="$(jq -n --arg t "${title:-$1}" --arg h "$2" --arg b "${brief}" '{title: $t, head: $h, base: "main",
            body: ("Brief: `" + $b + "`. Opened by the task poller: it posts the plan here, reads your comments, and runs the task after you add the label `approved`.")}' |
            api -X POST "repos/${R}/pulls" --input - --jq .number)" || return 1
        [[ $pr =~ ^[0-9]+$ ]] || return 1
        api_quiet -X POST "repos/${R}/issues/${pr}/assignees" -f "assignees[]=${OWNER_LOGIN}" ||
            sb_log "warn: could not assign #${pr}"
        sb_log "$1 opened PR #${pr}"
    fi
    sset '.pr = ($p | tonumber)' --arg p "$pr"
}

# Put the task into `blocked` with a reason comment.
block() { # task pr reason
    local why="${3//<!-- sb-agent/<!-- removed:sb-agent}"
    sset '.block_reason = $r' --arg r "${why:0:500}"
    if [[ -n $2 ]]; then
        printf '**Blocked.** %s\n' "${why}" >"${SB_STATE_DIR}/note.md"
        comment "$2" "${SB_STATE_DIR}/note.md" >/dev/null || sb_log "warn: could not comment on #$2"
        label_add "$2" blocked || sb_log "warn: could not add label blocked to #$2"
    fi
    sset '.phase = "blocked"'
    sb_log "$1 blocked: $(tr -c 'A-Za-z0-9 ._:/`,()-' '?' <<<"${why:0:300}")"
}

# ---------------------------------------------------------------- reading GitHub
# Rebuild state from the PR when the state file is missing (GitHub is the source of truth).
reconcile() { # task pr labels
    local tmp="${SB_STATE_DIR}/tmp" m kind sha at phase
    mkdir -p "${tmp}"
    api_list "repos/${R}/issues/$2/comments?per_page=100" >"${tmp}/ic.json"
    sset '.pr = ($p | tonumber)' --arg p "$2"
    # The poller's marker is the last one in an agent comment; Claude's text has markers stripped.
    m="$(jq -r --arg a "${AGENT_LOGIN}" --arg t "$1" '[.[] | select(.user.login == $a)
        | {at: .created_at, m: ([(.body // "") | match("<!-- sb-agent " + $t + " kind=(plan|execute) sha=([0-9a-f]{40}) -->"; "g")] | last)}
        | select(.m != null)] | last // empty | "\(.m.captures[0].string) \(.m.captures[1].string) \(.at)"' "${tmp}/ic.json")"
    if [[ -z $m ]]; then
        sb_log "$1 reconcile: PR #$2 has no agent marker yet"
        return 0
    fi
    read -r kind sha at <<<"$m"
    api_list "repos/${R}/pulls/$2/reviews?per_page=100" >"${tmp}/rv.json"
    api_list "repos/${R}/pulls/$2/comments?per_page=100" >"${tmp}/rc.json"
    phase=awaiting-approval
    [[ $kind == execute ]] && phase="done"
    has_label "$3" "done" && phase="done"
    has_label "$3" blocked && phase=blocked
    sset 'def upto($l; $f): ([$l[0][] | select((.[$f] // "") <= $at) | .id] | max // 0);
        .phase = $ph | .seen_head = $s | .agent_heads = [$s] | .plan_comment_at = $at
        | .plan_sha = (if $k == "plan" then $s else .plan_sha end)
        | .cursors = {issue_comment: upto($ic; "created_at"), review: upto($rv; "submitted_at"),
                      review_comment: upto($rc; "created_at")}' \
        --arg k "$kind" --arg s "$sha" --arg at "$at" --arg ph "$phase" \
        --slurpfile ic "${tmp}/ic.json" --slurpfile rv "${tmp}/rv.json" --slurpfile rc "${tmp}/rc.json"
    sb_log "$1 reconciled from PR #$2 (last agent ${kind} at ${sha:0:12}, phase ${phase})"
}

# New owner comments since the cursors -> markdown in $2. Advances cursors in $ST.
collect_comments() { # pr outfile task
    local src path list cur new max
    : >"$2"
    for src in issue_comment review review_comment; do
        case $src in
        issue_comment) path="issues/$1/comments" ;;
        review) path="pulls/$1/reviews" ;;
        review_comment) path="pulls/$1/comments" ;;
        esac
        list="$(api_list "repos/${R}/${path}?per_page=100")"
        cur="$(sget ".cursors.${src}")"
        new="$(jq -c --argjson c "${cur:-0}" '[.[] | select(.id > $c)] | sort_by(.id)' <<<"${list}")"
        [[ $new == "[]" ]] && continue
        jq -r --arg o "${OWNER_LOGIN}" --arg a "${AGENT_LOGIN}" '.[]
            | select(.user.login != $a and (.user.login != $o or .user.type != "User"))
            | "\(.id) \(.user.login)"' <<<"${new}" |
            while read -r id login; do sb_log "$3 ignored comment ${id} by ${login}: not the owner"; done
        jq -r --arg o "${OWNER_LOGIN}" --arg s "${src}" '.[]
            | select(.user.login == $o and .user.type == "User" and ((.body // "") | length) > 0)
            | "### Owner comment \(.id) (\($s), \(.created_at // .submitted_at)\(if .path then ", \(.path):\(.line // .original_line // "?")" else "" end))\n\n\(.body)\n"' \
            <<<"${new}" >>"$2"
        max="$(jq '[.[].id] | max' <<<"${new}")"
        sset '.cursors[$s] = ([.cursors[$s], ($n | tonumber)] | max)' --arg s "${src}" --arg n "${max}"
    done
}

# Is the latest `approved` label valid? A rejected label is removed and explained on the PR.
check_approval() { # task pr prj head branch
    local ev id login type created why=""
    ev="$(api_list "repos/${R}/issues/$2/events?per_page=100" |
        jq -c '[.[] | select(.event == "labeled" and .label.name == "approved")] | last // empty')"
    [[ -n $ev ]] || return 1
    id="$(jq -r .id <<<"${ev}")"
    [[ $id == "$(sget .approved_event_id)" ]] && return 1
    login="$(jq -r '.actor.login // ""' <<<"${ev}")"
    type="$(jq -r '.actor.type // ""' <<<"${ev}")"
    created="$(jq -r '.created_at // ""' <<<"${ev}")"
    if [[ $login != "${OWNER_LOGIN}" || $type != User ]]; then
        why="set by ${login}, only ${OWNER_LOGIN} can approve"
    elif [[ -n "$(sget .pending_comment)" || -z "$(sget .plan_sha)" || -z "$(sget .plan_comment_at)" ]]; then
        why="the latest plan has no comment yet"
    elif [[ ! $created > "$(sget .plan_comment_at)" ]]; then
        why="set before the latest plan"
    elif [[ $4 != "$(sget .plan_sha)" ]]; then
        why="the branch moved after the plan"
    elif [[ "$(jq -r '"\(.base.ref) \(.head.ref) \(.head.repo.full_name)"' <<<"$3")" != "main $5 ${R}" ]]; then
        why="PR base/head does not match the task branch"
    fi
    sset '.approved_event_id = $i' --arg i "$id"
    if [[ -n $why ]]; then
        label_del "$2" approved
        printf 'Label `approved` ignored: %s.\n' "$why" >"${SB_STATE_DIR}/note.md"
        comment "$2" "${SB_STATE_DIR}/note.md" >/dev/null || true
        state_save
        sb_log "$1 ignored label approved (event ${id}) by ${login}: ${why}"
        return 1
    fi
    if [[ ${CLAUDE_RUNNER} != wrapper ]]; then
        label_del "$2" approved
        block "$1" "$2" "Execute refused: runner \`${CLAUDE_RUNNER}\`, execute runs need the sandbox wrapper."
        state_save
        return 1
    fi
    if [[ ${EXECUTE_DOCS_ONLY} == 1 ]] && ! brief_docs_only "$1" "$4"; then
        label_del "$2" approved
        block "$1" "$2" "Execute refused: EXECUTE_DOCS_ONLY=1, and this brief is not marked \`- **Docs only:** yes\`."
        state_save
        return 1
    fi
    return 0
}

# Owner removed `blocked`? Only an `unlabeled` event by the owner counts; otherwise the label is restored.
check_unblock() { # task pr
    local ev id
    ev="$(api_list "repos/${R}/issues/$2/events?per_page=100" |
        jq -c '[.[] | select(.event == "unlabeled" and .label.name == "blocked")] | last // empty')"
    [[ -n $ev ]] || ev='{}'
    id="$(jq -r '.id // empty' <<<"${ev}")"
    if [[ -n $id && $id != "$(sget .unblock_event_id)" &&
        "$(jq -r '"\(.actor.login) \(.actor.type)"' <<<"${ev}")" == "${OWNER_LOGIN} User" ]]; then
        sset '.unblock_event_id = $i' --arg i "$id"
        return 0
    fi
    label_add "$2" blocked && sb_log "$1 label blocked restored (not removed by the owner)"
    return 1
}

# ---------------------------------------------------------------- one task
process_task() { # branch head
    local branch=$1 head=$2 task phase pr="" prj="" labels="" trigger="" reason="" seen kind files brief actor parent
    task="$(task_of "$branch")"
    local ign
    ign="${SB_STATE_DIR}/ignored/$(key "branch-${branch}")"
    if [[ ! -f "$(state_file "$task")" && -f $ign && "$(<"${ign}")" == "$head" ]]; then
        return 0 # known ignored head, nothing to say again
    fi
    state_load "$task" "$branch"
    if [[ "$(sget .branch)" != "$branch" ]]; then
        log_ignored_once "branch-${branch}" "$head" "branch ${branch}: ${task} belongs to $(sget .branch)"
        return 0
    fi
    phase="$(sget .phase)"
    [[ $phase == closed ]] && return 0

    pr="$(sget .pr)"
    if [[ -z $pr ]]; then
        pr="$(find_pr "$branch" open)"
        if [[ -z $pr && ! -f "$(state_file "$task")" && -n "$(find_pr "$branch" closed)" ]]; then
            sset '.phase = "closed"'
            state_save
            sb_log "${task} has a closed PR, not planned again"
            return 0
        fi
        if [[ -n $pr ]]; then sset '.pr = ($p | tonumber)' --arg p "$pr"; fi
    fi
    if [[ -n $pr ]]; then
        prj="$(api "repos/${R}/pulls/${pr}")"
        if [[ "$(jq -r .state <<<"${prj}")" != open ]]; then
            sset '.phase = "closed"'
            state_save
            sb_log "${task} PR #${pr} is closed, task closed"
            return 0
        fi
        labels="$(jq -r '[.labels[].name] | join(" ")' <<<"${prj}")"
        if [[ $phase == new && ! -f "$(state_file "$task")" ]]; then
            reconcile "$task" "$pr" "$labels"
            phase="$(sget .phase)"
        fi
    fi

    if [[ -z $pr && $phase != new && $phase != planning && $phase != executing ]]; then
        if ensure_pr "$task" "$branch" "$(sget '.pending_comment // .plan_sha // .seen_head // empty' || true)"; then
            pr="$(sget .pr)"
            prj="$(api "repos/${R}/pulls/${pr}")"
            labels="$(jq -r '[.labels[].name] | join(" ")' <<<"${prj}")"
            if [[ $phase == blocked ]]; then
                block "$task" "$pr" "$(sget .block_reason)"
            fi
        else
            sb_log "${task} has no PR yet and opening one failed, retry next poll"
            state_save
            return 0
        fi
    fi

    # An earlier run was cut off (loop killed, reboot): it never reached its end.
    if [[ $phase == planning || $phase == executing ]]; then
        sset '.failures += 1'
        if [[ $phase == executing || "$(sget .failures)" -ge 2 ]]; then
            ensure_pr "$task" "$branch" "$head" || true
            if [[ $phase == planning ]]; then kind="plan run was interrupted twice"; else kind="execute run was interrupted"; fi
            block "$task" "$(sget .pr)" "The ${kind}. Check the branch, then comment to retry."
            sset '.seen_head = $h' --arg h "$head"
            state_save
            return 0
        fi
        # Undo what that run's trigger consumed (comment cursors, unblock event), so it triggers again.
        sset '. + (.last_run.prev // {}) | .phase = (.last_run.prev.phase // (if .plan_sha then "awaiting-approval" else "new" end))'
        phase="$(sget .phase)"
        sb_log "${task} previous plan run was interrupted, will retry"
    fi

    # Our push went out but its comment didn't: post a short replacement with the marker.
    if [[ -n "$(sget .pending_comment)" && -n $pr ]]; then
        local pc
        pc="$(sget .pending_comment)"
        printf 'Plan pushed as `%s`; the run summary was lost (poller interrupted). See `docs/tasks/%s-plan.md`. Adding `approved` applies to `%s` only.\n\n<!-- sb-agent %s kind=plan sha=%s -->\n' \
            "$pc" "$task" "$pc" "$task" "$pc" >"${SB_STATE_DIR}/note.md"
        if pc="$(comment "$pr" "${SB_STATE_DIR}/note.md")"; then
            sset '.pending_comment = null | .plan_comment_at = $t' \
                --arg t "$(cut -f2 <<<"${pc}" | grep -E '^[0-9]{4}-' || now)"
        fi
    fi

    if [[ $phase == "done" ]]; then
        [[ $head != "$(sget .seen_head)" ]] && sb_log "${task} is done, push ${head:0:12} ignored"
        sset '.seen_head = $h' --arg h "$head"
        state_save
        return 0
    fi
    ST0="${ST}" # state before this poll's trigger bookkeeping (restored on a transient failure)

    # --- branch head
    seen="$(sget .seen_head)"
    if [[ $head != "$seen" ]]; then
        if jq -e --arg h "$head" '.agent_heads | index($h)' >/dev/null <<<"${ST}"; then
            sset '.seen_head = $h' --arg h "$head"
        else
            gitr -C "${MP}" fetch -q origin "+refs/heads/${branch}:refs/heads/${branch}" "+refs/heads/main:refs/heads/main"
            if [[ $phase == new ]] && gitm -C "${MP}" merge-base --is-ancestor "$head" main; then
                log_ignored_once "branch-${branch}" "$head" "branch ${branch}: already merged into main"
                return 0
            fi
            brief="$(brief_path "$task" "$head")"
            if [[ "$(grep -c . <<<"${brief}" || true)" -ne 1 ]]; then
                log_ignored_once "branch-${branch}" "$head" "branch ${branch}: needs exactly one brief docs/tasks/${task}-<slug>.md"
                return 0
            fi
            actor="$(api "repos/${R}/activity?ref=refs/heads/${branch}&per_page=10" |
                jq -r --arg h "$head" '[.[] | select(.after == $h)][0].actor.login // empty')"
            if [[ -z $actor ]]; then
                sb_log "${task} push ${head:0:12} not in the activity log yet, retry next poll"
                return 0
            fi
            if [[ $actor == "${AGENT_LOGIN}" ]]; then
                # Our own push whose state write was lost. Adopt it only if it is exactly what an
                # interrupted plan run would have pushed; anything else from the App is suspicious.
                parent="$(gitm -C "${MP}" rev-parse -q --verify "${head}^" || true)"
                files="$(gitm -C "${MP}" diff --name-only "${head}^" "$head" 2>/dev/null || true)"
                if [[ "$(sget .last_run.kind)" == plan && -n $parent && $parent == "$(sget .last_run.base)" &&
                    $files == "docs/tasks/${task}-plan.md" ]]; then
                    sset '.agent_heads += [$h] | .seen_head = $h | .plan_sha = $h | .pending_comment = $h
                        | .phase = "awaiting-approval"' --arg h "$head"
                    state_save
                    sb_log "${task} adopted own push ${head:0:12}"
                else
                    ensure_pr "$task" "$branch" "$head" || true
                    block "$task" "$(sget .pr)" "Push \`${head:0:12}\` by the agent App does not match an interrupted plan run. Check it before unblocking."
                    sset '.seen_head = $h' --arg h "$head"
                    state_save
                fi
                return 0
            fi
            if [[ $actor != "${OWNER_LOGIN}" ]]; then
                log_ignored_once "push-${branch}" "$head" "push ${head:0:12} on ${branch} by ${actor}: not owner or agent"
                if [[ $phase != new && -n $pr ]]; then
                    block "$task" "$pr" "Push \`${head:0:12}\` by ${actor} is not from the owner or the agent. Remove it before unblocking."
                    sset '.seen_head = $h' --arg h "$head"
                    state_save
                fi
                return 0
            fi
            if gitm -C "${MP}" diff --name-only "main...${head}" | grep -Eq "${PROTECTED_RE}"; then
                ensure_pr "$task" "$branch" "$head" || return 1
                block "$task" "$(sget .pr)" "This branch changes agent config (\`claude/\`, \`CLAUDE.md\` or \`.github/\`). Not planned automatically; the owner handles it."
                sset '.seen_head = $h' --arg h "$head"
                state_save
                return 0
            fi
            if [[ $phase == new ]]; then
                kind="new task"
            else
                files="$(gitm -C "${MP}" diff --name-only "${seen:-main}" "$head" 2>/dev/null || true)"
                if [[ -n $files ]] && ! grep -qvx "docs/tasks/${task}-review\.md" <<<"${files}"; then
                    kind="review commit"
                elif grep -qxF "${brief}" <<<"${files}"; then
                    kind="brief changed"
                else
                    kind="branch changed: $(tr '\n' ' ' <<<"${files}" | cut -c1-200)"
                fi
            fi
            trigger=plan
            reason="${kind}"
        fi
    fi
    if [[ $phase == new && -z $trigger ]]; then
        trigger=plan
        reason="retry"
    fi

    # --- comments
    local cfile="${SB_STATE_DIR}/comments-${task}.md"
    : >"${cfile}"
    if [[ -n $pr && $phase != new ]]; then
        collect_comments "$pr" "${cfile}" "$task"
        if [[ -s ${cfile} ]]; then
            trigger=plan
            reason="${reason:+${reason}, }owner comments"
        fi
    fi

    # --- unblocked by the owner
    if [[ -z $trigger && $phase == blocked && -n $pr ]] && ! has_label "$labels" blocked; then
        if check_unblock "$task" "$pr"; then
            trigger=plan
            reason="label blocked removed by the owner"
        fi
    fi

    # --- approval
    if [[ -z $trigger && $phase == awaiting-approval ]] && has_label "$labels" approved; then
        if check_approval "$task" "$pr" "${prj}" "$head" "$branch"; then
            trigger=execute
            reason="approved"
        fi
    fi

    if [[ -z $trigger ]]; then
        state_save
        rm -f "${cfile}"
        sb_log "${task} no change"
        return 0
    fi
    if [[ -e ${RUN_MARK} ]]; then
        rm -f "${cfile}"
        sb_log "${task} ${trigger} deferred to the next poll (one Claude run per poll)"
        return 0
    fi
    : >"${RUN_MARK}"
    CANCEL_APPROVAL=0
    if [[ $trigger == plan ]] && has_label "$labels" approved; then CANCEL_APPROVAL=1; fi
    LABELS="${labels}"
    run_task "$task" "$branch" "$head" "$trigger" "$reason" "${cfile}"
}

# ---------------------------------------------------------------- runs
main_checkout_ok() {
    if [[ ! -d ${SB_MAIN_PRIVATE}/.git || -n "$(gitm -C "${SB_MAIN_PRIVATE}" status --porcelain)" ]]; then
        POLICY="the main checkout of the private repo is missing or has local changes (skills/settings come from it)"
        return 1
    fi
}

settings_ok() { # kind
    local f="${SB_MAIN_PRIVATE}/claude/headless/settings-$1.json" req
    if [[ $1 == execute ]]; then req=("${REQUIRED_DENIES_EXECUTE[@]}"); else req=("${REQUIRED_DENIES_PLAN[@]}"); fi
    if ! jq -e '(.permissions.deny // []) as $d | $ARGS.positional | all(. as $r | $d | index($r) != null)' \
        --args "${req[@]}" <"$f" >/dev/null 2>&1; then
        POLICY="headless settings for $1 are missing or lack the required deny rules"
        return 1
    fi
}

# Fail closed: is the configured runner usable for this run? Wrapper mode asks the root wrapper for its
# self-check before every run. Direct mode (Claude as this user, who holds the App key) never executes:
# the execute settings allow running tests, which would run code as this user.
runner_ok() { # kind task head
    local out
    case ${CLAUDE_RUNNER} in
    wrapper)
        out="$(sudo -n "${CLAUDE_WRAPPER}" check </dev/null 2>&1)" || true
        if [[ $out != ok ]]; then
            POLICY="sandbox wrapper self-check failed ($(head -c 300 <<<"${out}" | tr '\n' ';' | tr -c 'A-Za-z0-9 ._:;/=!-' '?'))"
            return 1
        fi
        ;;
    direct)
        if [[ $1 == execute ]]; then
            POLICY="runner is \`direct\` (no sandbox user): execute runs need the sandbox wrapper"
            return 1
        fi
        ;;
    *)
        POLICY="unknown CLAUDE_RUNNER (use wrapper or direct)"
        return 1
        ;;
    esac
}

space_ok() {
    local kb
    kb="$(df -Pk "${SB_WORK}" 2>/dev/null | awk 'NR == 2 {print $4}')"
    if [[ ! ${kb:-0} =~ ^[0-9]+$ || ${kb:-0} -lt $((MIN_FREE_GB * 1048576)) ]]; then
        POLICY="less than ${MIN_FREE_GB} GiB free for the work dir"
        return 1
    fi
}

# Fresh clones for Claude: the private task branch at exactly $head, the public repo at main (plan) or
# at the task branch / main (execute). Layout: $W/code (public clone, private/ inside), $W/home (fresh HOME
# for the run). Poller-only files (index, excludes, Claude's output) live in $P, which Claude can't reach.
# Sets W P CODE PRIV OUT PUB_BASE.
prepare_workdir() { # task branch head kind
    W="${SB_WORK}/$1"
    P="${SB_STATE_DIR}/run/$1"
    [[ $W =~ /T-[0-9]{3}$ ]] || return 1
    rm -rf -- "$P" && mkdir -p "$P" || return 1
    if [[ ${CLAUDE_RUNNER} == wrapper ]]; then
        # The work root belongs to root; the wrapper creates the task dir (or takes it back) for us.
        # shellcheck disable=SC2024  # the log is ours on purpose: written as this user, not as root
        sudo -n "${CLAUDE_WRAPPER}" prepare "$1" </dev/null >>"$P/wrapper.log" 2>&1 || return 1
        [[ -d $W && ! -L $W && -O $W ]] || return 1
        chmod -R u+rwX -- "$W" && find "$W" -mindepth 1 -delete || return 1
    else
        rm -rf -- "$W" && mkdir -p "$W" || return 1
    fi
    mkdir "$W/home" || return 1
    CODE="$W/code"
    PRIV="${CODE}/private"
    OUT="${CODE}/.sb-out"
    gitr -C "${MPUB}" fetch -q origin "+refs/heads/main:refs/heads/main" || return 1
    gitr -C "${MP}" fetch -q origin "+refs/heads/$2:refs/heads/$2" "+refs/heads/main:refs/heads/main" || return 1
    gitm -C "${MP}" cat-file -e "$3^{commit}" || return 1
    PUB_BASE="$(gitm -C "${MPUB}" rev-parse refs/heads/main)" || return 1
    if [[ $4 == execute ]] && gitr -C "${MPUB}" fetch -q origin "+refs/heads/task/$1:refs/heads/task/$1" 2>/dev/null; then
        PUB_BASE="$(gitm -C "${MPUB}" rev-parse "refs/heads/task/$1")" || return 1
    fi
    gitm clone -q --no-hardlinks --no-checkout "${MPUB}" "${CODE}" || return 1
    gitm -C "${CODE}" checkout -q --detach "${PUB_BASE}" || return 1
    gitm clone -q --no-hardlinks --no-checkout "${MP}" "${PRIV}" || return 1
    gitm -C "${PRIV}" checkout -q --detach "$3" || return 1
    if [[ ${CLAUDE_RUNNER} == wrapper ]]; then
        # Empty mount points: the wrapper binds a root-owned read-only copy of claude/ and CLAUDE.md here.
        mkdir "${CODE}/.claude" && : >"${CODE}/CLAUDE.md" || return 1
    else
        ln -s "${SB_MAIN_PRIVATE}/claude" "${CODE}/.claude" || return 1
        ln -s "${SB_MAIN_PRIVATE}/CLAUDE.md" "${CODE}/CLAUDE.md" || return 1
    fi
    mkdir -p "${OUT}" || return 1
    printf '/.sb-out/\n/private/\n/.claude\n/CLAUDE.md\n' >"$P/exclude-public"
    : >"$P/exclude-private"
}

write_context() { # task branch head kind reason commentsfile
    local review="absent"
    gitm -C "${MP}" cat-file -e "$3:docs/tasks/$1-review.md" 2>/dev/null && review="present"
    {
        printf '# Run context (written by sb-poll.sh)\n\n'
        printf -- '- Task: %s\n- Kind: %s\n- Reason: %s\n- Branch: %s\n- Head: %s\n' "$1" "$4" "$5" "$2" "$3"
        printf -- '- Brief: private/%s\n' "$(brief_path "$1" "$3" | sed -n 1p)"
        printf -- '- Plan file: private/docs/tasks/%s-plan.md\n' "$1"
        printf -- '- Review file: private/docs/tasks/%s-review.md (%s)\n' "$1" "${review}"
        printf -- '- Docs-only mode: %s\n' "$([[ ${DOCS_ONLY} == 1 ]] && echo yes || echo no)"
        printf -- '- Runner: %s\n' "${CLAUDE_RUNNER}"
        printf '\n## Branch vs. main (you have no git; this is the poller'"'"'s view)\n\n```\n'
        gitm -C "${MP}" log --oneline --no-decorate -n 30 "main..$3" || true
        gitm -C "${MP}" diff --stat=100 "main...$3" | tail -n 40 || true
        printf '```\n\n## New owner comments\n\n'
        if [[ -s $6 ]]; then cat "$6"; else printf '(none)\n'; fi
    } >"${OUT}/context.md"
}

# Time limit like "20m" -> seconds.
to_secs() {
    case $1 in
    *h) echo $((${1%h} * 3600)) ;;
    *m) echo $((${1%m} * 60)) ;;
    *s) echo "${1%s}" ;;
    *) echo "$1" ;;
    esac
}

run_claude() ( # kind task -- subshell: clean environment, no GitHub token
    local settings limit tok v
    settings="${SB_MAIN_PRIVATE}/claude/headless/settings-$1.json"
    limit="${PLAN_TIMEOUT}"
    [[ $1 == execute ]] && limit="${EXECUTE_TIMEOUT}"
    TOKEN=""
    while IFS= read -r v; do
        case $v in HOME | PATH | LANG | LC_ALL | TERM | USER | LOGNAME | TZ) ;; *) unset "$v" 2>/dev/null || true ;; esac
    done < <(compgen -e)
    if [[ ${CLAUDE_RUNNER} == wrapper ]]; then
        # The wrapper applies its own limits; this is only a backstop above them.
        exec 9>&- timeout --kill-after=60s "$(($(to_secs "${limit}") + 600))s" \
            sudo -n "${CLAUDE_WRAPPER}" "$1" "$2" </dev/null >"$P/claude.json" 2>"$P/claude.err"
    fi
    tok="$(<"${CLAUDE_TOKEN_FILE}")"
    export CLAUDE_CODE_OAUTH_TOKEN="${tok}"
    cd "${CODE}"
    exec 9>&- timeout --kill-after=60s "${limit}" "${CLAUDE_BIN}" -p "/task-$1 $2" \
        --setting-sources project --settings "${settings}" --permission-mode dontAsk \
        --strict-mcp-config --output-format json </dev/null >"$P/claude.json" 2>"$P/claude.err"
)

# One commit from a work tree's files on top of $base, built in a poller-owned mirror with a fresh
# index. Nothing in the work tree's .git is used. Prints the new sha, or $base if nothing changed.
build_commit() { # mirror worktree base message excludesfile
    local idx tree basetree
    idx="$P/index.$(key "$1")"
    rm -f "${idx}"
    GIT_INDEX_FILE="${idx}" gitm --git-dir="$1" --work-tree="$2" read-tree "$3" || return 1
    GIT_INDEX_FILE="${idx}" gitm --git-dir="$1" --work-tree="$2" -c core.excludesFile="$5" add -A || return 1
    tree="$(GIT_INDEX_FILE="${idx}" gitm --git-dir="$1" write-tree)" || return 1
    basetree="$(gitm --git-dir="$1" rev-parse "$3^{tree}")" || return 1
    if [[ $tree == "${basetree}" ]]; then
        printf '%s\n' "$3"
        return 0
    fi
    GIT_AUTHOR_NAME="Second Brain agent" GIT_AUTHOR_EMAIL="${AGENT_EMAIL}" \
        GIT_COMMITTER_NAME="Second Brain agent" GIT_COMMITTER_EMAIL="${AGENT_EMAIL}" \
        gitm --git-dir="$1" commit-tree "${tree}" -p "$3" -m "$4"
}

safe_names() { tr '\n' ' ' | tr -c 'A-Za-z0-9 ._/-' '?' | cut -c1-300; }

bad_modes() { # mirror base new -> true if the change adds symlinks or submodules
    gitm --git-dir="$1" diff --raw --no-renames "$2" "$3" | awk '{print $2}' | grep -Eq '^(120000|160000)$'
}

# Send a checked local commit through the API (sb_api_commit) and fetch the result into the mirror.
# Sets PUSHED (the remote sha) and adds a note when GitHub did not mark it Verified.
push_api() { # repo mirror parent local-commit branch
    local rc=0
    sb_api_commit "$@" || rc=$?
    if [[ $rc -ne 0 ]]; then
        sb_log "push to ${5} failed: ${API_ERR}"
        [[ $rc -eq 3 ]] && POLICY="${API_ERR}; nothing pushed to ${5}"
        return "$rc"
    fi
    PUSHED="${API_SHA}"
    gitr -C "$2" fetch -q origin "+refs/heads/$5:refs/heads/$5" ||
        sb_log "warn: could not fetch ${5} after the push"
    if [[ ${API_VERIFIED} != true ]]; then
        NOTES+="- Warning: commit \`${PUSHED:0:12}\` on \`$5\` is not shown as Verified (${API_REASON})."$'\n'
    fi
}

final_comment() { # kind task sha out
    BODY="${BODY//<!-- sb-agent/<!-- removed:sb-agent}" # only the poller writes markers
    {
        if [[ ${#BODY} -gt ${COMMENT_MAX} ]]; then
            printf '%s\n\n… (truncated, see the file on the branch)\n' "${BODY:0:${COMMENT_MAX}}"
        else
            printf '%s\n' "${BODY}"
        fi
        printf '\n---\n'
        printf 'Runner: `%s`.\n' "${CLAUDE_RUNNER}"
        [[ -n ${NOTES} ]] && printf '%s' "${NOTES}"
        if [[ $1 == plan ]]; then
            printf 'Plan `docs/tasks/%s-plan.md` at `%s`. **Adding the label `approved` applies to `%s` only.**\n' "$2" "$3" "$3"
            [[ ${CANCEL_APPROVAL} == 1 ]] && printf '\nLabel `approved` removed: the plan changed after it was set.\n'
        else
            printf 'Report `docs/tasks/%s-report.md` at `%s`.%s\n' "$2" "$3" "${PUBLIC_PR_NOTE:-}"
        fi
        printf '\n<!-- sb-agent %s kind=%s sha=%s -->\n' "$2" "$1" "$3"
    } >"$4"
}

publish_plan() { # task branch head
    local plan="docs/tasks/$1-plan.md" new pnew verdict out
    BODY="$(safe_read "${OUT}/comment.md" 20000)" || return 1
    [[ -n ${BODY} ]] || return 1
    verdict="$(safe_read "${OUT}/verdict" 40 | tr -cd 'a-z-' || true)"
    new="$(build_commit "${MP}" "${PRIV}" "$3" "$1: plan (task poller)" "$P/exclude-private")" || return 1
    pnew="$(build_commit "${MPUB}" "${CODE}" "${PUB_BASE}" "unused" "$P/exclude-public")" || return 1
    if [[ $pnew != "${PUB_BASE}" ]]; then
        POLICY="plan run changed the code checkout"
        return 3
    fi
    if [[ $new != "$3" ]]; then
        local pch
        pch="$(gitm --git-dir="${MP}" diff --name-only "$3" "$new")" || return 1
        if [[ $pch != "$plan" ]] || bad_modes "${MP}" "$3" "$new"; then
            POLICY="plan run changed files other than ${plan}: $(safe_names <<<"${pch}")"
            return 3
        fi
        push_api "${R}" "${MP}" "$3" "$new" "$2" || return $?
        new="${PUSHED}"
        PUSHED_PRIV="$new"
        sset '.agent_heads += [$n]' --arg n "$new"
    else
        # Revise without plan changes (answer only). A first plan must exist.
        gitm -C "${MP}" cat-file -e "$3:${plan}" 2>/dev/null || return 1
    fi
    sset '.seen_head = $n | .plan_sha = $n | .pending_comment = $n' --arg n "$new"
    state_save
    ensure_pr "$1" "$2" "$new" || return 1
    final_comment plan "$1" "$new" "$P/comment-final.md"
    out="$(comment "$(sget .pr)" "$P/comment-final.md")" || return 1
    sset '.pending_comment = null | .plan_comment_at = $t | .phase = "awaiting-approval"' \
        --arg t "$(cut -f2 <<<"${out}" | grep -E '^[0-9]{4}-' || now)"
    [[ ${CANCEL_APPROVAL} == 1 ]] && label_del "$(sget .pr)" approved
    has_label "${LABELS}" blocked && label_del "$(sget .pr)" blocked
    [[ $verdict == needs-architect ]] && { label_add "$(sget .pr)" needs-architect || true; }
    sb_log "$1 plan published at ${new:0:12} (verdict ${verdict:-none})"
}

publish_execute() { # task branch head
    local report="docs/tasks/$1-report.md" new pnew verdict out ppr="" deny pch pub="task/$1"
    BODY="$(safe_read "${OUT}/comment.md" 20000)" || return 1
    [[ -n ${BODY} ]] || return 1
    verdict="$(safe_read "${OUT}/verdict" 40 | tr -cd 'a-z-' || true)"
    [[ $verdict == blocked ]] || verdict="done"
    new="$(build_commit "${MP}" "${PRIV}" "$3" "$1: report (task poller)" "$P/exclude-private")" || return 1
    [[ $new != "$3" ]] || return 1
    pch="$(gitm --git-dir="${MP}" diff --name-only "$3" "$new")" || return 1
    if grep -qv '^docs/' <<<"${pch}" || bad_modes "${MP}" "$3" "$new"; then
        POLICY="private changes outside docs/: $(grep -v '^docs/' <<<"${pch}" | safe_names)"
        return 3
    fi
    grep -qxF "${report}" <<<"${pch}" || return 1
    pnew="$(build_commit "${MPUB}" "${CODE}" "${PUB_BASE}" "$1: implementation (task poller)" "$P/exclude-public")" || return 1
    if [[ $pnew != "${PUB_BASE}" ]]; then
        if [[ ${DOCS_ONLY} == 1 ]]; then
            POLICY="docs-only run, but the public checkout changed"
            return 3
        fi
        pch="$(gitm --git-dir="${MPUB}" diff --name-only "${PUB_BASE}" "$pnew")" || return 1
        [[ -n $pch ]] || return 1
        if grep -E "${PUBLIC_FORBIDDEN_RE}" <<<"${pch}" | grep -Evq "${PUBLIC_ALLOWED_RE}" || bad_modes "${MPUB}" "${PUB_BASE}" "$pnew"; then
            POLICY="forbidden path or file type in the public change: $(grep -E "${PUBLIC_FORBIDDEN_RE}" <<<"${pch}" | safe_names)"
            return 3
        fi
        grep -v '^[[:space:]]*$' "${PUBLIC_DENYLIST}" >"$P/deny.txt" 2>/dev/null || true
        if [[ ! -s $P/deny.txt ]]; then
            POLICY="no public denylist configured; a public push needs one"
            return 3
        fi
        gitm --git-dir="${MPUB}" diff --text "${PUB_BASE}" "$pnew" >"$P/public.diff" || return 1
        deny="$({
            grep '^+' "$P/public.diff"
            printf '%s\n' "${pch}"
        } | grep -ciFf "$P/deny.txt" || true)"
        if [[ ${deny:-0} -gt 0 ]]; then
            POLICY="the public change contains ${deny} line(s) or path(s) matching the private denylist; not pushed"
            return 3
        fi
        if grep -Eq "${DEP_FILES_RE}" <<<"${pch}"; then
            NOTES+="- Dependency change, owner check: $(grep -E "${DEP_FILES_RE}" <<<"${pch}" | safe_names)"$'\n'
        fi
    fi
    # Public first: if it fails nothing is published. After the first push every failure blocks.
    PUBLIC_PR_NOTE=""
    if [[ $pnew != "${PUB_BASE}" ]]; then
        push_api "${PUBLIC_REPO}" "${MPUB}" "${PUB_BASE}" "$pnew" "${pub}" || return $?
        pnew="${PUSHED}"
    fi
    if ! push_api "${R}" "${MP}" "$3" "$new" "$2"; then
        POLICY="the code branch was pushed but the report push failed (${API_ERR})"
        return 3
    fi
    new="${PUSHED}"
    PUSHED_PRIV="$new"
    sset '.agent_heads += [$n] | .seen_head = $n' --arg n "$new"
    state_save
    if [[ $pnew != "${PUB_BASE}" ]]; then
        ppr="$(api "repos/${PUBLIC_REPO}/pulls?head=${PUBLIC_REPO%%/*}:${pub}&state=open&per_page=10" |
            jq -r --arg b "${pub}" '[.[] | select(.head.ref == $b)][0].number // empty')" || ppr=""
        if [[ -z $ppr ]]; then
            ppr="$(jq -n --arg t "$1: implementation" --arg h "${pub}" '{title: $t, head: $h, base: "main",
                body: "Implementation for the task. Opened by the task poller."}' |
                api -X POST "repos/${PUBLIC_REPO}/pulls" --input - --jq .number)" || ppr=""
            [[ -n $ppr ]] && { api_quiet -X POST "repos/${PUBLIC_REPO}/issues/${ppr}/assignees" -f "assignees[]=${OWNER_LOGIN}" || true; }
        fi
        if [[ -z $ppr ]]; then
            POLICY="code and report pushed, but the code PR could not be opened"
            return 3
        fi
        PUBLIC_PR_NOTE=" Code PR: ${PUBLIC_REPO}#${ppr} (\`${pnew:0:12}\`)."
    fi
    final_comment execute "$1" "$new" "$P/comment-final.md"
    if ! out="$(comment "$(sget .pr)" "$P/comment-final.md")"; then
        POLICY="pushed, but the result comment failed"
        return 3
    fi
    label_del "$(sget .pr)" approved
    label_add "$(sget .pr)" "${verdict}" || sb_log "warn: could not add label ${verdict}"
    sset '.phase = $v' --arg v "${verdict}"
    sb_log "$1 execute published at ${new:0:12}${pnew:+, code ${pnew:0:12}} (${verdict})"
}

run_task() { # task branch head kind reason commentsfile
    local rc=0 fails
    PUSHED_PRIV=""
    NOTES=""
    DOCS_ONLY=0
    if [[ $4 == execute ]] && { [[ ${EXECUTE_DOCS_ONLY} == 1 ]] || brief_docs_only "$1" "$3"; }; then
        DOCS_ONLY=1
    fi
    printf '%s' "${ST0}" >"${SB_STATE_DIR}/tmp-st0.json"
    sset '.phase = $p | .last_run = {kind: $k, started: $s, base: $h,
            prev: ($st0[0] | {phase, cursors, unblock_event_id, approved_event_id})}' \
        --arg p "$([[ $4 == plan ]] && echo planning || echo executing)" --arg k "$4" --arg s "$(now)" --arg h "$3" \
        --slurpfile st0 "${SB_STATE_DIR}/tmp-st0.json"
    state_save
    POLICY=""
    if ! main_checkout_ok || ! settings_ok "$4" || ! runner_ok "$4" "$1" "$3" || ! space_ok; then
        rc=3
    elif ! prepare_workdir "$1" "$2" "$3" "$4"; then
        sb_log "$1 could not prepare the work dir"
        rc=1
    else
        write_context "$1" "$2" "$3" "$4" "$5" "$6"
        sb_log "$1 $4 run started (${5})"
        run_claude "$4" "$1" || rc=$?
        sb_log "$1 $4 run ended exit=${rc} runner=${CLAUDE_RUNNER} $(jq -r '"\(.subtype // "?") turns=\(.num_turns // "?") secs=\((.duration_ms // 0) / 1000 | floor)"' "$P/claude.json" 2>/dev/null || echo "(no json)")"
        if [[ ${CLAUDE_RUNNER} == wrapper && $rc -ge 64 && $rc -le 75 ]]; then
            # The wrapper refused or found something (see its exit codes); never retried silently.
            POLICY="the sandbox wrapper refused or flagged the run (exit ${rc}, see claude.err in the poller's run dir)"
            rc=3
        elif [[ $rc -eq 0 ]]; then
            if sb_token; then "publish_$4" "$1" "$2" "$3" || rc=$?; else rc=1; fi
        fi
    fi
    rm -f "$6"
    sset '.last_run.ended = $e | .last_run.exit = ($r | tonumber)' --arg e "$(now)" --arg r "$rc"
    if [[ $rc -eq 0 ]]; then
        sset '.failures = 0'
        state_save
        return 0
    fi
    fails=$(($(sget .failures) + 1))
    if [[ $rc -eq 3 || $fails -ge 2 ]]; then
        # Mark the current branch tip as seen (our push if one went out, else the head we ran on),
        # so a blocked task is not re-triggered by its own head.
        sset '.failures = ($f | tonumber) | .seen_head = $h' --arg f "$fails" --arg h "${PUSHED_PRIV:-$3}"
        ensure_pr "$1" "$2" "$3" || true
        [[ $4 == execute && -n "$(sget .pr)" ]] && label_del "$(sget .pr)" approved
        if [[ $rc -eq 3 ]]; then
            block "$1" "$(sget .pr)" "${4^} run rejected by the poller: ${POLICY}."
        else
            block "$1" "$(sget .pr)" "${4^} run failed twice (last exit ${rc}; 124 = time limit). Comment to retry."
        fi
    else
        # Transient: forget this poll's trigger bookkeeping so the next poll retries; keep what was pushed.
        printf '%s' "${ST}" >"${SB_STATE_DIR}/tmp-cur.json"
        ST="$(jq --slurpfile cur "${SB_STATE_DIR}/tmp-cur.json" --arg f "$fails" '$cur[0] as $c
            | .failures = ($f | tonumber) | .last_run = $c.last_run | .pr = $c.pr
            | .agent_heads = $c.agent_heads | .seen_head = $c.seen_head
            | .phase = (if $c.plan_sha != .plan_sha then "awaiting-approval" else .phase end)
            | .plan_sha = $c.plan_sha | .plan_comment_at = $c.plan_comment_at
            | .pending_comment = $c.pending_comment' <<<"${ST0}")"
        sb_log "$1 $4 failed (exit ${rc}, failure ${fails}/2), retry next poll"
    fi
    state_save
}

# Tasks whose branch is gone are closed; their state is removed 30 days later.
close_vanished() { # file with current task branches
    local f b
    for f in "${SB_STATE_DIR}"/tasks/T-*.json; do
        [[ -e $f ]] || continue
        b="$(jq -r .branch "$f")"
        grep -qxF "$b" "$1" && continue
        if [[ "$(jq -r .phase "$f")" != closed ]]; then
            jq '.phase = "closed"' "$f" >"$f.tmp" && mv "$f.tmp" "$f"
            sb_log "$(jq -r .task "$f") branch gone, task closed"
        elif [[ -n "$(find "$f" -mtime +30)" ]]; then
            rm -f -- "$f"
        fi
    done
}

main() {
    mkdir -p "${SB_STATE_DIR}/tasks" "${SB_STATE_DIR}/ignored" "${SB_STATE_DIR}/run" "${SB_MIRROR}"
    [[ ${CLAUDE_RUNNER} == wrapper ]] || mkdir -p "${SB_WORK}" # in wrapper mode root owns the work root
    chmod 700 "${SB_STATE_DIR}"
    exec 9>"${SB_STATE_DIR}/lock"
    if ! flock -n 9; then
        sb_log "busy, skipped"
        return 0
    fi
    rm -f "${RUN_MARK}"
    sb_token || sb_die "could not get a GitHub token"
    ensure_mirrors
    ensure_labels
    local refs sha ref branch task n=0 rc
    refs="$(gitr ls-remote --heads "${PRIVATE_URL}")" || sb_die "ls-remote of the private repo failed"
    : >"${SB_STATE_DIR}/branches"
    while read -r sha ref; do
        [[ -n ${ref:-} ]] || continue
        branch="${ref#refs/heads/}"
        [[ $branch == main ]] && continue
        if [[ $branch =~ ${TASK_BRANCH_RE} ]]; then
            printf '%s %s\n' "$branch" "$sha" >>"${SB_STATE_DIR}/branches"
        else
            log_ignored_once "branch-${branch}" "$sha" "branch ${branch}: not task/T-NNN-<slug>"
        fi
    done <<<"${refs}"
    sort -o "${SB_STATE_DIR}/branches" "${SB_STATE_DIR}/branches"
    declare -A seen_task=()
    while read -r -u 3 branch sha; do
        task="$(task_of "$branch")"
        # nit 5: a task id belongs to the branch its state was created for
        if [[ -f "$(state_file "$task")" && "$(jq -r .branch "$(state_file "$task")")" != "$branch" ]]; then
            log_ignored_once "branch-${branch}" "$sha" "branch ${branch}: ${task} belongs to $(jq -r .branch "$(state_file "$task")")"
            continue
        fi
        if [[ -n ${seen_task[$task]:-} ]]; then
            log_ignored_once "branch-${branch}" "$sha" "branch ${branch}: second branch for ${task}"
            continue
        fi
        seen_task[$task]=1
        n=$((n + 1))
        set +e
        (
            set -e
            process_task "$branch" "$sha"
        )
        rc=$?
        set -e
        [[ $rc -eq 0 ]] || sb_log "${task} error (exit ${rc}), skipped this poll"
    done 3<"${SB_STATE_DIR}/branches"
    cut -d' ' -f1 "${SB_STATE_DIR}/branches" >"${SB_STATE_DIR}/branches.names"
    close_vanished "${SB_STATE_DIR}/branches.names"
    [[ $n -gt 0 ]] || sb_log "no task branches"
    rm -f "${RUN_MARK}" "${SB_STATE_DIR}/tmp-cur.json" "${SB_STATE_DIR}/tmp-st0.json"
}

main "$@"
