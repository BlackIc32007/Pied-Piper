#!/usr/bin/env bash
# =============================================================
#  АнтиСкам — Live Demo Script
#  Запуск на презентации: ./demo.sh
#  Требования: сервер запущен на http://localhost:7860
# =============================================================

set -euo pipefail

API="http://localhost:7860"
GREEN="\033[32m"
YELLOW="\033[33m"
RED="\033[31m"
CYAN="\033[36m"
BOLD="\033[1m"
RESET="\033[0m"

echo ""
echo -e "${BOLD}${CYAN}╔══════════════════════════════════════════════╗${RESET}"
echo -e "${BOLD}${CYAN}║         🛡️  АнтиСкам  — LIVE DEMO            ║${RESET}"
echo -e "${BOLD}${CYAN}╚══════════════════════════════════════════════╝${RESET}"
echo ""

# ── Проверить что сервер запущен ─────────────────────────────
echo -e "${YELLOW}▸ Проверка сервера...${RESET}"
if ! curl -sf "$API/api/stats" > /dev/null; then
  echo -e "${RED}✗ Сервер не отвечает на $API${RESET}"
  echo -e "  Запустите сначала:  ${BOLD}python server.py${RESET}"
  exit 1
fi
echo -e "${GREEN}✓ Сервер работает${RESET}"
echo ""

# ── Тестовые видео ───────────────────────────────────────────
# Замените URL на реальные ссылки перед презентацией
DEMO_URLS=(
  # Высокий риск — казино / ставки
  "https://www.tiktok.com/@casino_demo/video/000000000000000001"
  # Высокий риск — финансовая пирамида
  "https://www.tiktok.com/@invest_demo/video/000000000000000002"
  # Средний риск — крипто
  "https://www.instagram.com/reel/DemoReel001/"
  # Низкий риск — обычный контент (контрольный пример)
  "https://www.tiktok.com/@normal_user/video/000000000000000004"
  # Высокий риск — реферальная схема
  "https://www.instagram.com/reel/DemoReel002/"
)

LABELS=(
  "TikTok — Казино/ставки       (ожидаем: 🔴 высокий риск)"
  "TikTok — Финансовая пирамида (ожидаем: 🔴 высокий риск)"
  "Instagram — Крипто-скам      (ожидаем: 🟡 средний риск)"
  "TikTok — Обычный контент     (ожидаем: 🟢 низкий риск)"
  "Instagram — Реферальная схема (ожидаем: 🔴 высокий риск)"
)

echo -e "${BOLD}Отправка ${#DEMO_URLS[@]} тестовых видео в систему...${RESET}"
echo ""

for i in "${!DEMO_URLS[@]}"; do
  URL="${DEMO_URLS[$i]}"
  LABEL="${LABELS[$i]}"
  echo -e "  ${CYAN}[$(( i+1 ))/${#DEMO_URLS[@]}]${RESET} $LABEL"

  RESPONSE=$(curl -sf -X POST "$API/api/monitoring/start" \
    -H "Content-Type: application/json" \
    -d "{
      \"tiktok_hashtags\": [],
      \"tiktok_accounts\": [],
      \"instagram_hashtags\": [],
      \"instagram_accounts\": [],
      \"manual_urls\": [\"$URL\"],
      \"interval_sec\": 30
    }" 2>/dev/null || echo '{"ok":false}')

  if echo "$RESPONSE" | grep -q '"ok":true'; then
    echo -e "     ${GREEN}✓ Принято${RESET}"
  else
    echo -e "     ${YELLOW}⚠ Ответ: $RESPONSE${RESET}"
  fi

  sleep 0.5
done

echo ""
echo -e "${BOLD}${GREEN}✓ Все видео отправлены в очередь обработки!${RESET}"
echo ""
echo -e "${BOLD}Откройте дашборд:${RESET}  ${CYAN}${API}${RESET}"
echo ""
echo -e "Пайплайн для каждого видео:"
echo -e "  ${CYAN}1.${RESET} yt-dlp скачивает видео"
echo -e "  ${CYAN}2.${RESET} Whisper транскрибирует аудио"
echo -e "  ${CYAN}3.${RESET} Gemini 2.5 Flash анализирует кадры + текст"
echo -e "  ${CYAN}4.${RESET} Результат появляется live через WebSocket"
echo ""
echo -e "Статистика обновится через несколько секунд:"
echo ""

# Показать текущие stats после паузы
sleep 3
STATS=$(curl -sf "$API/api/stats" 2>/dev/null || echo "{}")
TOTAL=$(echo "$STATS" | grep -o '"total":[0-9]*' | grep -o '[0-9]*' || echo "?")
PROGRESS=$(echo "$STATS" | grep -o '"in_progress":[0-9]*' | grep -o '[0-9]*' || echo "?")
HIGH=$(echo "$STATS" | grep -o '"high_risk":[0-9]*' | grep -o '[0-9]*' || echo "?")

echo -e "  📊 Обработано:    ${BOLD}$TOTAL${RESET}"
echo -e "  ⏳ В обработке:   ${BOLD}$PROGRESS${RESET}"
echo -e "  🔴 Высокий риск:  ${BOLD}${RED}$HIGH${RESET}"
echo ""
