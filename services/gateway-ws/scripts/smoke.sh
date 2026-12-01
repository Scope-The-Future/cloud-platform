#!/usr/bin/env bash
# Шаги 1–3 и 7–8 из п. 10 документа. Запуск:
#   ADMIN_TOKEN=... BASE=http://localhost:8080/api/v1 ./smoke.sh
set -euo pipefail
BASE=${BASE:-http://localhost:8080/api/v1}
j() { python3 -c "import sys,json; print(json.load(sys.stdin)$1)"; }
A=(-H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json")
J=(-H "Content-Type: application/json")
PUB=$(openssl rand -base64 32)   # 44 символа base64, как у настоящего ключа

PID=$(curl -sf "${A[@]}" -d "{\"name\":\"Test\",\"address\":\"Addr $RANDOM\"}" $BASE/admin/points | j "['point_id']")
echo "point_id=$PID"
curl -sf "${A[@]}" -d '{}' $BASE/admin/points/$PID/code >/dev/null

for i in 1 2 3 4 5 6; do
  curl -s -o /dev/null -w "неверный код #$i -> %{http_code}\n" "${J[@]}" \
    -d "{\"point_id\":\"$PID\",\"code\":\"AAAA-AAAA\",\"wg_public_key\":\"$PUB\"}" $BASE/provision
done   # ждём 403 x5, затем 429

CODE=$(curl -sf "${A[@]}" -d '{}' $BASE/admin/points/$PID/code | j "['code']")
R=$(curl -sf "${J[@]}" -d "{\"point_id\":\"$PID\",\"code\":\"$CODE\",\"wg_public_key\":\"$PUB\"}" $BASE/provision)
echo "provision OK, vpn_address=$(echo "$R" | j "['vpn']['vpn_address']")"
TOKEN=$(echo "$R" | j "['activation_token']")

curl -s -o /dev/null -w "тот же код ещё раз -> %{http_code} (ждём 409)\n" "${J[@]}" \
  -d "{\"point_id\":\"$PID\",\"code\":\"$CODE\",\"wg_public_key\":\"$PUB\"}" $BASE/provision
curl -s -w "\nactivate снаружи VPN -> %{http_code} (ждём 403)\n" "${J[@]}" \
  -d "{\"point_id\":\"$PID\",\"activation_token\":\"$TOKEN\"}" $BASE/activate
echo "дальше: поднять туннель (wg-quick up) и повторить /activate через VPN -> 200, затем 409 already_active"
