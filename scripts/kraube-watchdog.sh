#!/bin/sh
# Сторож kraube-шлюза и cc-shim'а: проверяет healthz; при падении — пересоздаёт
# s6-сервисы. Молчит, когда всё в порядке (пустой stdout = тишина в no_agent-кроне).
#
# Ожидаемая раскладка (см. SKILL.md):
#   $HERMES_HOME/s6-services/kraube/run       — сервис шлюза
#   $HERMES_HOME/s6-services/kraube-shim/run  — сервис shim'а
# HERMES_HOME по умолчанию: ~/.hermes
#
# Если у вас НЕ s6-overlay (обычный systemd и т.п.) — замените блок перезапуска
# на `systemctl --user restart kraube kraube-shim` (юниты — в scripts/systemd/).

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
S6_DIR="$HERMES_HOME/s6-services"
URL="http://127.0.0.1:8787/healthz"
SHIM_URL="http://127.0.0.1:8788/healthz"
MSG=""

restart_service() {
  # $1 = имя сервиса
  if [ ! -d "/run/service/$1" ]; then
    cp -r "$S6_DIR/$1" "/run/service/$1" 2>/dev/null
  fi
  /command/s6-svscanctl -a /run/service >/dev/null 2>&1
}

# --- kraube ---
if ! curl -sf -m 5 "$URL" >/dev/null 2>&1; then
  restart_service kraube
  sleep 5
  if curl -sf -m 5 "$URL" >/dev/null 2>&1; then
    MSG="⚠️ Шлюз kraube (Claude-подписка) падал и был автоматически перезапущен."
  else
    MSG="🚨 Шлюз kraube (Claude-подписка) не отвечает, автозапуск не помог. Нужна ручная проверка (kraube login / логи сервиса)."
  fi
fi

# --- kraube-cc-shim (маскировка под Claude Code, порт 8788) ---
if ! curl -sf -m 5 "$SHIM_URL" >/dev/null 2>&1; then
  restart_service kraube-shim
  sleep 3
  if curl -sf -m 5 "$SHIM_URL" >/dev/null 2>&1; then
    MSG="$MSG
⚠️ kraube-cc-shim падал и был автоматически перезапущен."
  else
    MSG="$MSG
🚨 kraube-cc-shim (порт 8788) не отвечает, автозапуск не помог. Нужна ручная проверка."
  fi
fi

# Пустой MSG = тишина; иначе одно сообщение со всеми событиями
[ -n "$MSG" ] && printf '%s\n' "$MSG"
exit 0
