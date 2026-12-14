#!/bin/bash
# baby-hospital 배포 스크립트 (Synology NAS에서 root로 실행)
#   sudo ./deploy.sh          변경이 있으면 pull → 문법 검사 → 재시작 → 헬스체크 (실패 시 자동 롤백)
#   sudo ./deploy.sh --quiet  변경이 없으면 아무것도 출력하지 않음 (DSM 작업 스케줄러용)
# 환경 변수: BRANCH(main) CONTAINER(babycare) PORT(8485) PROJECT(baby-hospital)
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
BRANCH="${BRANCH:-main}"
CONTAINER="${CONTAINER:-babycare}"
PORT="${PORT:-8485}"
PROJECT="${PROJECT:-baby-hospital}"   # Container Manager에서 만든 프로젝트 이름과 같아야 함
LOG="$APP_DIR/deploy.log"
QUIET=0; [[ "${1:-}" == "--quiet" ]] && QUIET=1
export PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }
g()   { git -C "$APP_DIR" -c safe.directory="$APP_DIR" "$@"; }
compose() {
  if docker compose version >/dev/null 2>&1; then docker compose -p "$PROJECT" -f "$APP_DIR/docker-compose.yml" "$@"
  else docker-compose -p "$PROJECT" -f "$APP_DIR/docker-compose.yml" "$@"; fi
}

# 동시 실행 방지 (스케줄러 + 수동 실행 겹침)
LOCKDIR="/tmp/${PROJECT}-deploy.lock"
if ! mkdir "$LOCKDIR" 2>/dev/null; then [[ $QUIET == 1 ]] || echo "다른 배포가 실행 중이에요"; exit 0; fi
trap 'rmdir "$LOCKDIR"' EXIT

if ! g fetch --quiet origin "$BRANCH"; then log "ERROR git fetch 실패 (네트워크/인증 확인)"; exit 1; fi
OLD="$(g rev-parse HEAD)"
NEW="$(g rev-parse "origin/$BRANCH")"
if [[ "$OLD" == "$NEW" ]]; then [[ $QUIET == 1 ]] || log "변경 없음 (${OLD:0:7})"; exit 0; fi

if [[ -n "$(g status --porcelain --untracked-files=no)" ]]; then
  log "ERROR NAS에서 직접 수정된 파일이 있어 중단해요. 'git status'로 확인 후 정리하세요"; exit 1
fi

CHANGED="$(g diff --name-only "$OLD" "$NEW")"
log "배포 시작 ${OLD:0:7} → ${NEW:0:7} ($(g log -1 --format=%s "$NEW"))"
echo "$CHANGED" | sed 's/^/    /' | tee -a "$LOG"

if ! g merge --ff-only --quiet "origin/$BRANCH"; then
  log "ERROR fast-forward 불가 (force push 등으로 히스토리가 바뀜). 수동 확인 필요"; exit 1
fi

restart_app() {
  if echo "$CHANGED" | grep -qx 'docker-compose.yml'; then compose up -d
  else docker restart "$CONTAINER" >/dev/null; fi
}
healthy() {
  for _ in $(seq 1 15); do
    curl -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}
rollback() {
  log "롤백 → ${OLD:0:7}"
  g reset --hard --quiet "$OLD"
  restart_app
  if healthy; then log "롤백 완료, 이전 버전으로 정상 동작 중"; else log "ERROR 롤백 후에도 비정상. 'docker logs $CONTAINER' 확인"; fi
  exit 1
}

# 1) 문법 검사: 코드가 bind mount라 pull 즉시 컨테이너에 보임 → 재시작 전에 검사
if docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
  if ! docker exec "$CONTAINER" python -c "import ast;ast.parse(open('/app/server.py',encoding='utf-8').read())" 2>>"$LOG"; then
    log "ERROR server.py 문법 오류"; rollback
  fi
fi

# 2) 재시작 + 헬스체크
if ! restart_app >>"$LOG" 2>&1; then log "ERROR 재시작 실패"; rollback; fi
if healthy; then log "배포 완료 ${NEW:0:7}"; else log "ERROR 헬스체크 실패"; rollback; fi
