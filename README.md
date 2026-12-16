# Analytics Ticket Copilot

Курсовий проєкт AI Engineering. Автор: Nataliya Lamonova. Гілка `course` зібрана з верхівки `hw4`.

Презентацію на занятті не встигли через ліміт часу; посилання для перегляду: https://www.youtube.com/watch?v=xaeVDi7jE20

## Що це

Jira-тікет про хибну фінансову цифру. Один шлях веде від питання до коментаря: модель, інструменти MCP і пошук по корпусу працюють разом. Агент називає один шар (RDL, семантична модель або пул даних Databricks) і один розділ спеки. Людина й далі виправляє і викладає зміну на DEV. QA й далі підписує. GitHub pull request немає.

## Запуск

Сервіс піднімає одна команда:

```bash
make run
```

Це API: `uvicorn` на порту 8000. Без `REDIS_URL` процес бере in-memory Redis. Той самий процес відповідає на `POST /v1/ask` і `POST /v1/ask/stream`. Модель за замовчуванням `scripted-react-v1`. Якщо задано `GEMINI_API_KEY`, той самий HTTP-шлях кличе Gemini з інструментами і пошуком, а не голий чат. CI ключ не задає.

На чистій копії один раз: `make setup`. Перевірка: `make hw4-check`.

```bash
curl -s -X POST http://127.0.0.1:8000/v1/ask \
  -H 'X-API-Key: dev-key' -H 'Content-Type: application/json' \
  -d '{"question":"У BUGS-42 хибна цифра маржі. Назви один шар і розділ спеки."}'
```

Коментар у Jira пишеться лише після підтвердження в коді (`approvals`). Якщо в процесі є файл з ключами `ATLASSIAN_SITE`, `ATLASSIAN_EMAIL`, `ATLASSIAN_API_TOKEN`, `ATLASSIAN_PROJECT_KEY`, нотатка публікується в проєкт BUGS на `https://nlamonova.atlassian.net`. Файл не в репозиторії і не в логах. Якщо файла немає, запис лишається в локальному `NoteStore`. Це демо-шлях.

## Архітектура

```
питання
  → guardrails, ліміт, бюджет
  → агент (scripted-react-v1 або Gemini з tool calling)
       → lookup_ticket        MCP, каталог BUGS
       → search_corpus        пошук по корпусу спек
       → calculate
       → file_triage_note     лише після підтвердження в коді
  → коментар у Jira Cloud або локальний NoteStore
```

Людина викладає зміну на DEV. QA підписує. Pull request у продукті немає.

## Виміряна користь

Живі перефрази пройшли 3/3 (2026-12-14, `evals/hw3_live.json`). Відповідь на хибну цифру називає один шар і один розділ спеки: RDL і SPEC-FIN-030, розділ «3. Критерії приймання та типові помилки звірки». Коментар у тікеті вже вказує, де правити цифру. Людина далі сама викладає зміну на DEV.

Живий рахунок і затримка цього повного шляху ще не зняті: `GEMINI_API_KEY` у прогоні не було, суму USD не вигадано. Статус у `evals/hw4_benchmark.json`, об'єкт `measurement.full_path`: `pending_api_key`. Попередні $0.5315 на 1000 це голий виклик моделі без пошуку і без інструментів (`measurement.model_only_retired`), не цей шлях. CI лишається скриптовим і ключ провайдера не отримує.
