# Analytics Ticket Copilot

Курсовий проєкт AI Engineering. Автор: Nataliya Lamonova. Гілка `course` зібрана з верхівки `hw4`.

Презентацію на занятті не встигли через ліміт часу; посилання для перегляду: https://www.youtube.com/watch?v=xaeVDi7jE20

## Що це

Jira-тікет про хибну фінансову цифру. Агент звіряє його зі SPEC-FIN або SPEC-OPS, називає один шар (RDL, семантична модель або пул даних Databricks) і пише коментар у Jira. Людина й далі виправляє і викладає зміну на DEV. QA й далі підписує. GitHub pull request немає.

## Запуск

Сервіс піднімає одна команда:

```bash
make run
```

Це API HW4: `uvicorn` на порту 8000. Без `REDIS_URL` процес бере in-memory Redis. Модель за замовчуванням `scripted-react-v1`.

На чистій копії один раз: `make setup`.

Перевірка:

```bash
make hw4-check
```

Запит до вже запущеного сервісу:

```bash
curl -s -X POST http://127.0.0.1:8000/v1/ask \
  -H 'X-API-Key: dev-key' -H 'Content-Type: application/json' \
  -d '{"question":"Який статус і priority у BUGS-42?"}'
```

## Архітектура

- **HW1.** Витягування структури з тексту тікета: `make hw1-run` або `python main.py --hw1`.
- **HW2.** Пошук по корпусу специфікацій і регламентів.
- **HW3.** Агент і MCP: тікет, пошук, розрахунок, нотатка.
- **HW4.** HTTP API: ліміти, guardrails, траси.

Докладніше: `REPORT.md`, `docs/PROJECT.md`.

## Межі

Скриптовий gate (`make hw4-check`) — не живий годинник і не рахунок провайдера.

Жива вартість: $0.4418 на 1000 запитів, 2026-12-07, `evals/hw4_benchmark.json`.

Живі перефрази: 3/3, `evals/hw3_live.json`.

Пошук HW2: Recall@1 1.000 у конфігурації `hybrid_rrf_rerank_latest`, `evals/hw2_retrieval_results.json`.
