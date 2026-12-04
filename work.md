# work.md — research-pipeline

## Правила
- Детали — в подкаталогах `research/<slug>/`; здесь одна строка на задачу.
- Артефакты jsonl append-only; статус конвейера — `research_status` / `python <skill>/scripts/research.py status`.

## Активно
- (нет)

## Контекст / сделано
- **Пилот pilot-thinking ЗАВЕРШЁН (2026-12-04)**: nothink 27/27 vs think 26/27 correct; thinking не дал выигрыша, дороже ×2.9 (токены ×3.3, латентность ×1.8). Отчёт: research/pilot-thinking/report.md, stats.json.
- Конвейер: скилл `research-pipeline` (глобальный, scripts/research.py) + плагин `research-pipeline` (инструменты research_status/research_phase — работали в живой сессии). Ключ Caila: env → ~/.config/caila/api-key.txt → auth-стор opencode (sqlite ro).
- Схема ролей: планер Sonnet 5.5 (опционально), генератор/исполнитель GLM flash, судья Kimi K3.1 Pro (слепой, другая семья), кросс-чек google-ai (опция).
- Уроки пилота вшиты в SKILL.md: проверка эталонов человеком (flash браковал ~19% answer keys), probe thinking-параметров (работает только reasoning_effort), merge-семантика gen.

## Чекпоинт
- Подтверждено (2026-12-04): pilot-thinking завершён end-to-end за 36.71 ₽ из 120 ₽ (генерация 0.98, прогоны 0.93, судья 34.8). Судья 54/54 с первой попытки, ноль стоп-бака. Итог: на кейсах у потолка (correct ≥96% в обеих руках) thinking не улучшает качество; датасет для реального сравнения нужен сложнее (base fail-rate 30–60%).
- Следующий шаг: первое реальное исследование на конвейере (по выбору пользователя); при необходимости — генерация сложных кейсов с проверкой эталонов человеком.
