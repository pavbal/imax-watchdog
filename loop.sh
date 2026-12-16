#!/usr/bin/env bash
# Opakuje kontrolu každých INTERVAL_MINUTES a ukládá stav do repa. Běží uvnitř
# jednoho dlouhého běhu GitHub Actions; workflow pak samo spustí další.
#
# Proč ne prostý cron: GitHub plánované běhy masivně vynechává. U veřejných
# watchdogů s cronem 4x za hodinu vycházely skutečné rozestupy 2 až 4 hodiny
# (medián), nejhorší 26 hodin.
#
# Při chybném nastavení zapíše na výstup kroku chain=false a další běh se
# nespustí. Ve všech ostatních případech na něj workflow naváže.
set -uo pipefail

BRANCH=${GITHUB_REF_NAME:-main}
INTERVAL=$(( ${INTERVAL_MINUTES:-10} * 60 ))
DURATION=$(( ${LOOP_MINUTES:-330} * 60 ))
MAX_CRASHES=3

# Při rebase znamená "theirs" náš lokální commit: když někdo mezitím ručně
# upraví stejné místo state.json, platí stav, ze kterého už odešla zpráva.
sync_repo() {
  timeout 60 git pull -q --rebase -X theirs origin "$BRANCH" && return 0
  git rebase --abort 2>/dev/null
  return 1
}

commit_state() {
  if [[ -n "$(git status --porcelain -- state.json)" ]]; then
    if ! { git add state.json &&
           git commit -q -m "Stav rozpisu $(TZ=Europe/Prague date '+%Y-%m-%d %H:%M')"; }; then
      echo "::warning::Commit stavu selhal."
      return 1
    fi
  fi
  [[ -z "$(git log --oneline "origin/$BRANCH..HEAD")" ]] && return 0
  local i
  for i in 1 2 3; do
    if sync_repo && timeout 60 git push -q origin "HEAD:$BRANCH"; then
      echo "Stav odeslán do repa."
      return 0
    fi
    sleep $(( i * 5 ))
  done
  echo "::warning::Stav se nepodařilo odeslat do repa, zkusím to po další kontrole."
  return 1
}

# Celé ve funkci: git pull může tenhle soubor za běhu přepsat a bash čte
# skript průběžně.
main() {
  local started end rc crashes=0 wait_s saved
  end=$(( $(date +%s) + DURATION ))
  while :; do
    started=$(date +%s)
    # Změny configu nebo ručně upravený stav se tak projeví do další kontroly.
    sync_repo || echo "::warning::git pull selhal, jedu s tím, co mám."

    timeout 480 python watchdog.py
    rc=$?
    saved=true
    commit_state || saved=false

    if (( rc == 3 )); then
      echo "chain=false" >> "${GITHUB_OUTPUT:-/dev/null}"
      return 1
    elif (( rc != 0 )); then
      crashes=$(( crashes + 1 ))
      echo "::warning::Kontrola skončila kódem $rc ($crashes. v řadě)."
      if (( crashes >= MAX_CRASHES )); then
        return 1   # červený běh = e-mail od GitHubu; další běh přesto naváže
      fi
    else
      crashes=0
    fi

    (( started + INTERVAL >= end )) && break
    wait_s=$(( started + INTERVAL - $(date +%s) ))
    (( wait_s > 0 )) && sleep "$wait_s"
  done
  if [[ $saved == false ]]; then
    echo "::error::Stav není uložený v repu, další běh může některé termíny ohlásit znovu."
    return 1
  fi
  return 0
}

main "$@"; exit $?
