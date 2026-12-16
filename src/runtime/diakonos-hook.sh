#!/bin/sh
# Fixed metadata only. No Python, stdin parsing, socket or delivery timeout.
exec >/dev/null 2>&1
umask 077
tab=${1-} agent=${2-} channel=${3-}
scope= event= commit= summary=
case ${4-} in
  READY|notify|UserPromptSubmit|PreToolUse|PostToolUse|PermissionRequest|Stop|StopFailure|SessionStart|SessionEnd|Notification.permission_prompt|Notification.idle_prompt|Notification.elicitation_dialog)
    event=${4-} commit=${5-} summary=${6-}
    [ "$#" -lt 7 ] || scope=${7-}
    ;;
  *) scope=${4-} event=${5-} commit=${6-} summary=${7-} ;;
esac
strict=0
[ "$event" != READY ] || strict=1
fail() { exit "$strict"; }
case "$tab" in ''|*[!0-9a-f]*) fail;; esac
[ "${#tab}" -eq 16 ] || fail
if [ -n "$scope" ]; then
  [ "${#scope}" -eq 36 ] || fail
  case "$scope" in ????????-????-????-????-????????????) ;; *) fail;; esac
  case "$scope" in *[!0-9a-f-]*) fail;; esac
fi
case "$agent" in claude|codex) ;; *) fail;; esac
case "$channel" in dev|stable) ;; *) fail;; esac
case "$event" in
  READY|notify|UserPromptSubmit|PreToolUse|PostToolUse|PermissionRequest|Stop|StopFailure|SessionStart|SessionEnd|Notification.permission_prompt|Notification.idle_prompt|Notification.elicitation_dialog)
    case "$scope" in
      '') ;;
      ????????-????-????-????-????????????) case "$scope" in *[!0-9a-f-]*) fail;; esac ;;
      *) fail ;;
    esac
    case "$event" in
      READY)
        case "$commit" in ''|*[!0-9a-f]*) fail;; esac
        { [ "${#commit}" -eq 40 ] || [ "${#commit}" -eq 64 ]; } && [ -n "$summary" ] || fail
        ;;
      notify) [ "$agent" = codex ] || fail ;;
      UserPromptSubmit|PreToolUse|PostToolUse|PermissionRequest|Stop|StopFailure|SessionStart|SessionEnd|Notification.permission_prompt|Notification.idle_prompt|Notification.elicitation_dialog)
        [ "$agent" = claude ] || fail
        ;;
      *) fail ;;
    esac
    ;;
  *) fail ;;
esac
statehome=${DIAKONOS_STATE_HOME:-$HOME/.local/state/diakonos}
directory=$statehome/events/$channel/$tab
pending=$directory/pending
if [ -n "${DIAKONOS_GUEST_PENDING-}" ]; then
  [ "$DIAKONOS_GUEST_PENDING" = "/run/diakonos-events/$channel/$tab/pending" ] || fail
  directory=$DIAKONOS_GUEST_PENDING
  pending=$directory
  /usr/bin/mountpoint -q "$pending" || fail
else
  mkdir -p "$pending" || fail
/usr/bin/sync "$directory/pending" "$directory" "$statehome/events/$channel" "$statehome/events" "$statehome" "$statehome/.." || fail
fi
write_event() {
  tmp= record=
  trap '[ -z "$tmp" ] || rm -f -- "$tmp"; [ -z "$record" ] || rm -f -- "$record"' EXIT
  /usr/bin/flock -x 9 || return 1
  [ -n "${DIAKONOS_GUEST_PENDING-}" ] || [ ! -e "$directory/guest-producer" ] || return 1
  sequence=0
  if [ -f "$directory/sequence" ]; then
    IFS= read -r sequence < "$directory/sequence" || return 1
  fi
  case "$sequence" in ''|*[!0-9]*) return 1;; esac
  next=$((sequence + 1))
  [ "$next" -gt "$sequence" ] || return 1
  stamp=$(/usr/bin/date +%s%N) || return 1
  case "$stamp" in ''|*[!0-9]*) return 1;; esac
  # Allocate before publishing: interruption may leave a gap, never reuse a sequence.
  tmp=$directory/.sequence.$$
  printf '%s\n' "$next" > "$tmp" && /usr/bin/sync "$tmp" && mv -f -- "$tmp" "$directory/sequence" && /usr/bin/sync "$directory" || return 1
  tmp=
  record=$directory/.event.$$
  if [ "$event" = READY ]; then
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$agent" "$event" "$stamp" "$next" "$commit" "$summary" "$scope" > "$record" || return 1
  else
    if [ -n "$scope" ]; then
      printf '%s\t%s\t%s\t%s\t%s\n' "$agent" "$event" "$stamp" "$next" "$scope" > "$record" || return 1
    else
      printf '%s\t%s\t%s\t%s\n' "$agent" "$event" "$stamp" "$next" > "$record" || return 1
    fi
  fi
  /usr/bin/sync "$record" || return 1
  name=$(printf '%020d.event' "$next")
  mv -f -- "$record" "$pending/$name" || return 1
  record=
  /usr/bin/sync "$pending" "$directory" || return 1
}
if (write_event) 9> "$directory/writer.lock"; then exit 0; else fail; fi
