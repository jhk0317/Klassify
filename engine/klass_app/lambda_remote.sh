#!/usr/bin/env bash
# Klassify's helper on a rented instance. The app uploads it to /home/ubuntu/klassify/remote.sh and runs one named step
# at a time: sudo -n bash remote.sh <step> [args]. Every step prints key=value lines on stdout; other output goes to
# stderr. Secrets (the Hugging Face token, the vLLM key, the Lambda key) arrive on stdin and are never in an argv.
#
# KLASSIFY_ROOTFS prefixes the file paths the steps touch. It exists for the local tests only: sudo resets the
# environment, so on an instance it is always empty.
set -euo pipefail

ROOTFS="${KLASSIFY_ROOTFS:-}"
KDIR="$ROOTFS/home/ubuntu/klassify"
HF_DIR="$KDIR/hf"
ETC="$ROOTFS/etc/klassify"
CONTAINER=klassify-vllm

die() { echo "$*" >&2; exit 2; }

is_number() {
  case "${1:-}" in ''|*[!0-9]*) return 1 ;; esac
}

is_number_or_none() {
  [ "${1:-}" = none ] || is_number "${1:-}"
}

step_gpu() {
  local rows first
  rows=$(nvidia-smi --query-gpu=driver_version,name,memory.total --format=csv,noheader,nounits)
  first=$(printf '%s\n' "$rows" | head -n 1)
  echo "driver=$(printf '%s' "$first" | cut -d, -f1 | sed 's/^ *//;s/ *$//')"
  echo "gpus=$(printf '%s\n' "$rows" | grep -c .)"
  echo "gpu_name=$(printf '%s' "$first" | cut -d, -f2 | sed 's/^ *//;s/ *$//')"
  echo "gpu_mem_mib=$(printf '%s' "$first" | cut -d, -f3 | sed 's/^ *//;s/ *$//')"
}

step_pull() {
  local image=${1:?image_ref}
  docker pull -q "$image" >&2
  echo "image_id=$(docker image inspect --format '{{.Id}}' "$image")"
}

# watchdog ---------------------------------------------------------------------------------------------------------

# watchdog_decide <now> <ts> <running> <limit_h|none> <idle_m|none>: terminate when the engine says nothing is running
# and the idle time is up, or when the heartbeat is older than the limit. Otherwise wait.
decide() {
  local now=${1:-} ts=${2:-} running=${3:-} limit=${4:-} idle=${5:-}
  is_number "$now" && is_number "$ts" && is_number "$running" || die "watchdog_decide: numbers expected"
  is_number_or_none "$limit" && is_number_or_none "$idle" || die "watchdog_decide: a number or none expected"
  local age=$((now - ts))
  if [ "$running" = 0 ] && [ "$idle" != none ] && [ "$age" -ge $((idle * 60)) ]; then
    echo terminate
  elif [ "$limit" != none ] && [ "$age" -ge $((limit * 3600)) ]; then
    echo terminate
  else
    echo wait
  fi
}

step_watchdog_install() {
  local id=${1:?instance_id} api=${2:?api_base} key
  case "$id" in ''|*[!A-Za-z0-9]*) die "watchdog_install: bad instance id" ;; esac
  case "$api" in https://*|http://*) ;; *) die "watchdog_install: bad api base" ;; esac
  case "$api" in *[[:space:]\'\"\\]*) die "watchdog_install: bad api base" ;; esac
  IFS= read -r key || true
  [ -n "$key" ] || die "watchdog_install: no key on stdin"
  umask 077
  mkdir -p "$ETC"
  printf 'Authorization: Bearer %s\n' "$key" > "$ETC/auth"
  printf 'INSTANCE_ID=%s\nAPI_BASE=%s\n' "$id" "$api" > "$ETC/watchdog.conf"
  chmod 600 "$ETC/auth" "$ETC/watchdog.conf"
  printf '%s 1 12 none\n' "$(date +%s)" > "$ETC/heartbeat"
  chmod 600 "$ETC/heartbeat"
  if [ -z "$ROOTFS" ]; then
    install -m 0755 "${BASH_SOURCE[0]}" /usr/local/sbin/klassify-watchdog
    cat > /etc/systemd/system/klassify-watchdog.service <<'UNIT'
[Unit]
Description=Klassify watchdog

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/klassify-watchdog watchdog_tick
UNIT
    cat > /etc/systemd/system/klassify-watchdog.timer <<'UNIT'
[Unit]
Description=Klassify watchdog timer

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
UNIT
    systemctl daemon-reload
    systemctl enable --now klassify-watchdog.timer >&2
  fi
  echo "watchdog=1"
}

step_watchdog_remove() {
  if [ -z "$ROOTFS" ]; then
    systemctl disable --now klassify-watchdog.timer >&2 || true
    rm -f /etc/systemd/system/klassify-watchdog.service /etc/systemd/system/klassify-watchdog.timer \
      /usr/local/sbin/klassify-watchdog
    systemctl daemon-reload || true
  fi
  rm -rf "$ETC"
  echo "watchdog=0"
}

step_heartbeat() {
  local running=${1:?running} limit=${2:?limit} idle=${3:?idle}
  is_number "$running" && is_number_or_none "$limit" && is_number_or_none "$idle" || die "heartbeat: bad arguments"
  umask 077
  mkdir -p "$ETC"
  printf '%s %s %s %s\n' "$(date +%s)" "$running" "$limit" "$idle" > "$ETC/heartbeat.tmp"
  mv "$ETC/heartbeat.tmp" "$ETC/heartbeat"
}

step_watchdog_tick() {
  [ -r "$ETC/heartbeat" ] && [ -r "$ETC/watchdog.conf" ] || exit 0
  local ts running limit idle id api verdict
  read -r ts running limit idle < "$ETC/heartbeat"
  id=$(sed -n 's/^INSTANCE_ID=//p' "$ETC/watchdog.conf" | head -n 1)
  api=$(sed -n 's/^API_BASE=//p' "$ETC/watchdog.conf" | head -n 1)
  verdict=$(decide "$(date +%s)" "$ts" "$running" "$limit" "$idle")
  if [ "$verdict" = terminate ]; then
    curl -sS --max-time 20 -H "@$ETC/auth" -H 'Content-Type: application/json' \
      -d "{\"instance_ids\":[\"$id\"]}" "$api/instance-operations/terminate"
  fi
}

# download ---------------------------------------------------------------------------------------------------------

# The grep patterns come from a descriptor (<(printf ...), printf is a builtin), so the token is in no argv.
# grep -q exits 0 on a match even when another file in the list errors (without -q a read error wins, status 2). Status 2
# with no match is "unknown": the files are checked one by one, and one that still exists but cannot be read fails
# closed (reported as left); one that vanished (a process that ended) is skipped.
token_in_files() {  # token_in_files <file>...: succeeds when one of them holds the token, or cannot be checked
  local rc=0 f
  grep -qsF -f <(printf '%s\n' "$HF_TOKEN") -- "$@" || rc=$?
  [ "$rc" -eq 0 ] && return 0
  [ "$rc" -eq 1 ] && return 1
  for f in "$@"; do
    rc=0
    grep -qsF -f <(printf '%s\n' "$HF_TOKEN") -- "$f" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    if [ "$rc" -ge 2 ] && [ -e "$f" ]; then return 0; fi
  done
  return 1
}

token_left() {
  [ -n "$HF_TOKEN" ] || return 1
  local f
  for f in "$HF_DIR/token" "$HF_DIR/stored_tokens" "$ROOTFS/root/.cache/huggingface/token" \
    "$ROOTFS/home/ubuntu/.cache/huggingface/token"; do
    [ -e "$f" ] && return 0
  done
  # files under the cache smaller than 1 MB, in chunks so the argument list stays short
  local chunk=() n=0
  while IFS= read -r -d '' f; do
    chunk+=("$f")
    n=$((n + 1))
    if [ "$n" -ge 200 ]; then
      token_in_files "${chunk[@]}" && return 0
      chunk=()
      n=0
    fi
  done < <(find "$HF_DIR" -type f -size -1048576c -print0 2> /dev/null)
  if [ "$n" -gt 0 ]; then
    token_in_files "${chunk[@]}" && return 0
  fi
  # the environment of every other process (under ROOTFS in the tests, so a runner's own processes never decide them)
  chunk=()
  for f in "$ROOTFS"/proc/[0-9]*/environ; do
    [ -r "$f" ] || continue
    [ "$f" = "$ROOTFS/proc/$$/environ" ] && continue
    chunk+=("$f")
  done
  if [ "${#chunk[@]}" -gt 0 ]; then
    token_in_files "${chunk[@]}" && return 0
  fi
  return 1
}

run_download() {  # run_download <entrypoint>
  local entry=$1 token_flag=() exclude=() p
  [ -z "$HF_TOKEN" ] || token_flag=(-e HF_TOKEN)
  if [ "${#DL_PATTERNS[@]}" -gt 0 ]; then
    if [ "$entry" = hf ]; then
      # the image's huggingface_hub (>= 2.0, typer) takes one value per --exclude: the words after it would be
      # FILENAMES, which make the patterns the only files to fetch and the excludes ignored (L5: no weights at all)
      for p in "${DL_PATTERNS[@]}"; do exclude+=(--exclude "$p"); done
    else
      # huggingface-cli (huggingface_hub < 1.0, argparse nargs="*"): a repeated --exclude keeps only its last value
      exclude=(--exclude "${DL_PATTERNS[@]}")
    fi
  fi
  HF_TOKEN="$HF_TOKEN" docker run --rm ${token_flag[@]+"${token_flag[@]}"} \
    -v "$HF_DIR:/root/.cache/huggingface" --entrypoint "$entry" "$DL_IMAGE" \
    download "$DL_REPO" --revision "$DL_SHA" ${exclude[@]+"${exclude[@]}"} >&2
}

weights_in_snapshot() {  # the .safetensors files (the weights the check requires) vLLM will find offline for the sha
  local snap="$HF_DIR/hub/models--${DL_REPO//\//--}/snapshots/$DL_SHA"
  if [ -d "$snap" ]; then
    { find -L "$snap" -type f -name '*.safetensors' 2> /dev/null || true; } | wc -l | tr -d ' '
  else
    echo 0
  fi
}

step_download() {
  DL_IMAGE=${1:?image_ref}
  DL_REPO=${2:?repo}
  DL_SHA=${3:?sha}
  shift 3
  DL_PATTERNS=("$@")
  HF_TOKEN=""
  IFS= read -r HF_TOKEN || true
  mkdir -p "$HF_DIR"
  local rc=0
  run_download hf || rc=$?
  # 125, 126 and 127 are docker's own: no such entrypoint in this image
  if [ "$rc" -ge 125 ] && [ "$rc" -le 127 ]; then
    rc=0
    run_download huggingface-cli || rc=$?
  fi
  rm -f "$HF_DIR/token" "$HF_DIR/stored_tokens" "$ROOTFS/root/.cache/huggingface/token" \
    "$ROOTFS/home/ubuntu/.cache/huggingface/token"
  if token_left; then
    echo "token_left=1"
    exit 3
  fi
  echo "token_cleared=1"
  [ "$rc" -eq 0 ] || exit "$rc"
  # a download that fetched nothing still exits 0, and vLLM would only fail later, offline, for want of a snapshot
  local weights
  weights=$(weights_in_snapshot)
  echo "weights=$weights"
  if [ "$weights" -eq 0 ]; then
    echo "download: the snapshot holds no .safetensors weights" >&2
    exit 4
  fi
}

step_progress() {
  local bytes=0
  if [ -d "$HF_DIR" ]; then bytes=$(du -sb "$HF_DIR" | cut -f1); fi
  echo "bytes=$bytes"
}

# vLLM -------------------------------------------------------------------------------------------------------------

step_vllm_start() {
  local image=${1:?image_ref} repo=${2:?repo} sha=${3:?sha} dtype=${4:?dtype} max_len=${5:?max_len} tp=${6:?tp}
  local parser=${7:?parser} reasoning=${8:?reasoning} compat=${9:?compat}
  IFS= read -r VLLM_API_KEY || true
  [ -n "$VLLM_API_KEY" ] || die "vllm_start: no key on stdin"
  export VLLM_API_KEY
  docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
  local env_flags=(-e HF_HUB_OFFLINE=1 -e VLLM_API_KEY)
  [ "$compat" != 1 ] || env_flags+=(-e VLLM_ENABLE_CUDA_COMPATIBILITY=1)
  local tool_flags=()
  [ "$parser" = - ] || tool_flags=(--enable-auto-tool-choice --tool-call-parser "$parser")
  [ "$reasoning" = - ] || tool_flags+=(--reasoning-parser "$reasoning")
  local id
  id=$(docker run -d --name "$CONTAINER" --gpus all --ipc=host --restart unless-stopped \
    -p 127.0.0.1:8000:8000 -v "$HF_DIR:/root/.cache/huggingface" \
    "${env_flags[@]}" "$image" \
    --model "$repo" --revision "$sha" --served-model-name "$repo" --dtype "$dtype" \
    --max-model-len "$max_len" --gpu-memory-utilization 0.90 --tensor-parallel-size "$tp" \
    ${tool_flags[@]+"${tool_flags[@]}"} --generation-config auto)
  echo "container=$id"
}

step_vllm_restart() {
  docker restart "$CONTAINER" > /dev/null
  echo "container=$CONTAINER"
}

# restarts and state let the app see a crash loop (--restart unless-stopped) without waiting out its health limit
step_vllm_info() {
  local running=0 image_id digest="" restarts state
  if [ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER" 2> /dev/null || true)" = true ]; then running=1; fi
  image_id=$(docker inspect --format '{{.Image}}' "$CONTAINER" 2> /dev/null || true)
  if [ -n "$image_id" ]; then
    digest=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image_id" 2> /dev/null \
      | head -n 1 | sed 's/.*@//' || true)
  fi
  restarts=$(docker inspect --format '{{.RestartCount}}' "$CONTAINER" 2> /dev/null || true)
  state=$(docker inspect --format '{{.State.Status}}' "$CONTAINER" 2> /dev/null || true)
  echo "image_digest=$digest"
  echo "running=$running"
  echo "restarts=${restarts:-0}"
  echo "state=${state:-missing}"
}

step_vllm_log() {
  docker logs --tail 50 "$CONTAINER" 2>&1
}

step=${1:-}
[ "$#" -eq 0 ] || shift
case "$step" in
  gpu|pull|watchdog_install|watchdog_remove|heartbeat|watchdog_tick|download|progress|vllm_start|vllm_restart|vllm_info|vllm_log)
    "step_$step" "$@" ;;
  watchdog_decide) decide "$@" ;;
  *) die "unknown step: $step" ;;
esac
