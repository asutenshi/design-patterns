#!/usr/bin/env bash
# Запуск на отдельном экземпляре приложения с начальными данными.
# Использование: bash Docs/Examples/recipe_cleanup.sh http://127.0.0.1:8080
set -euo pipefail

api_url="${1:-http://127.0.0.1:8080}/api"
ingredient_id=$(curl -fsS "$api_url/entities/nomenclature" |
    jq -er '.[] | select(.name == "Морковь") | .id')

summarize() {
    jq --arg id "$ingredient_id" '
        map({
            id,
            name,
            matches: ([.items[] | recurse(.base[]?) | select(.nomenclature.id == $id)] | length)
        })
    '
}

echo 'До удаления (matches — число вхождений моркови, включая основания):'
before=$(curl -fsS "$api_url/entities/recipe" | summarize)
jq -e 'any(.[]; .matches > 0)' <<< "$before" >/dev/null
jq 'map(del(.id))' <<< "$before"

status=$(curl -fsS -o /dev/null -w '%{http_code}' -X DELETE "$api_url/entities/nomenclature/$ingredient_id")
test "$status" = 204
echo "DELETE /api/entities/nomenclature/$ingredient_id -> $status"

echo 'После удаления:'
after=$(curl -fsS "$api_url/entities/recipe" | summarize)
test "$(jq -c 'map(.id)' <<< "$before")" = "$(jq -c 'map(.id)' <<< "$after")"
jq -e 'all(.[]; .matches == 0)' <<< "$after" >/dev/null
jq 'map(del(.id))' <<< "$after"

echo 'Записи журнала об очистке:'
curl -fsS -X POST -H 'Content-Type: application/json' -d '{"filters":[]}' "$api_url/logs" |
    jq -e --arg id "$ingredient_id" '
        map(select((.message | startswith("Из состава рецепта")) and (.message | contains($id)))) |
        select(length > 0) | map({period, level, subsystem, message})
    '
