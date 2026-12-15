# Локальный запуск и полная проверка ProjectVPN

**[Запустить закрытую бету](docs/ops/BETA_RU.md)** · [Файлы запуска на Mac](ops/macos) · [Что осталось до пилота](docs/ops/PILOT_RU.md)

На подготовленном Mac начните с `ProjectVPN Bot.command` для четырёх учебных покупателей и кнопок бота. Также можно открыть `ProjectVPN Xray.command` для проверки выдачи и возврата или `ProjectVPN Beta.command` для сохранения учебных заказов между запусками. Режимы Bot и Xray создают временную панель и проверяют реальное соединение внутри Mac. В режиме Beta используется имитация выдачи. Платежи во всех трёх режимах учебные. Для этих запусков разделы про Docker и настройку рабочего `.env` можно пропустить.

Инструкция охватывает CAP-01–03, PLAN-01, OPS-01–06, MSG-01–02 и BOT-01–03 на схеме `20261215_0023`. Разделы про Docker предназначены для Linux Mint, Ubuntu и других дистрибутивов Linux с Docker Compose v2.

[Личный кабинет, подтверждение цены и QR-код](docs/ops/BOT_RU.md).
[Доставка сообщений и настройки клиента](docs/ops/NOTIFICATIONS_RU.md).
[Готовность к пилоту и внешние интеграции](docs/ops/PILOT_RU.md).
[Обновление, пауза продаж и шесть аварийных ситуаций](docs/ops/DEPLOYMENT_RU.md).
Для наблюдения за операциями подготовлены [панели, приёмник и настройки](docs/ops/MONITORING_RU.md).
Для резервного копирования и восстановления есть [отдельная инструкция](docs/ops/RECOVERY_RU.md).
Хост хранения и приём WAL на рабочих серверах не настраивались.

15.12.2026 для бронирования и смены тарифа выполнены только критичные проверки.
[Порядок включения и ограничения](docs/adr/0006-capacity-and-plan-ru.md).
Предыдущие результаты относятся к PAY-05.

12.12.2026 на PostgreSQL 16.2 и Redis 7.4.2 прошли 558 тестов Python без пропусков
и 10 тестов админки. Пять дополнительных сценариев на изолированной 3x-ui
прошли с локальной очередью. Ответы ЮKassa смоделированы. Сервисы запускались локальными процессами. Команды
Docker Compose ниже в этом прогоне не выполнялись.
Ревизия `20261212_0011` добавляет недостающие записи
статуса узлов, не меняя существующие данные. До первого опроса новый узел
имеет статус `unknown`. По умолчанию worker опрашивает узлы при запуске и
по минутному расписанию. Если вы меняли `NODE_STATUS_SYNC_INTERVAL_SECONDS`,
используйте делитель 60 для секунд или целое число минут, делящее час.
Порог свежести должен покрывать два интервала плюс таймаут запроса.

Предыдущая автоматическая проверка (сентябрь, схема 0010):

- GitHub Actions: [`35254302019`](https://github.com/Military05/ProjectVPN/actions/runs/35254302019);
- полный набор на PostgreSQL 16 и Redis: `337 passed`, `0 skipped`;
- `docker compose build --no-cache`, миграция, API, worker, node-agent,
  Prometheus, admin UI/API и сборка bot успешно проверены.

## 1. Что установить

Понадобятся:

- Git;
- Docker Engine и Docker Compose v2;
- Python 3.12 — только если вы хотите запускать тесты с ноутбука;
- Node.js — только для отдельной синтаксической проверки JavaScript панели.

Проверка:

```bash
git --version
docker --version
docker compose version
python3 --version
```

Пользователь должен иметь право запускать Docker. Если команда требует `sudo`,
либо используйте `sudo`, либо настройте Docker-группу по документации вашей ОС.

## 2. Скачать или обновить проект

Ветка [codex/qa-01-upgrades](https://github.com/Military05/ProjectVPN/tree/codex/qa-01-upgrades)
опубликована отдельно от `main`. Базовый коммит — `912d639`. Если вы восстановили
проект из пакета, переходите к разделу 3. Для изолированного запуска из пакета
оставьте копию без `.env`.

Для первого скачивания используйте отдельный каталог.

```bash
git clone --branch codex/qa-01-upgrades https://github.com/Military05/ProjectVPN.git
cd ProjectVPN
```

Для обновления ранее скачанной копии проверьте локальные изменения, затем перейдите на ветку.

```bash
git status
git fetch origin refs/heads/codex/qa-01-upgrades:refs/remotes/origin/codex/qa-01-upgrades
git switch codex/qa-01-upgrades
git merge --ff-only origin/codex/qa-01-upgrades
git rev-parse HEAD
```

## 3. Создать локальный `.env`

```bash
cp .env.example .env
nano .env
```

Минимально замените следующие значения:

```dotenv
APP_ENV=dev
POSTGRES_PASSWORD=СЛУЧАЙНЫЙ_ПАРОЛЬ_БАЗЫ
DATABASE_URL=postgresql+asyncpg://shopbot:СЛУЧАЙНЫЙ_ПАРОЛЬ_БАЗЫ@postgres:5432/shopbot
INTERNAL_API_KEY=СЛУЧАЙНЫЙ_ВНУТРЕННИЙ_КЛЮЧ
ADMIN_API_TOKEN=СЛУЧАЙНЫЙ_ТОКЕН_АДМИНА
NODE_AGENT_SHARED_SECRET=СЛУЧАЙНЫЙ_КЛЮЧ_УЗЛА
DEMO_NODE_SHARED_SECRET=ТОТ_ЖЕ_СЛУЧАЙНЫЙ_КЛЮЧ_УЗЛА
PANEL_MODE=stub
NODE_AGENT_RUNTIME_MODE=stub
NODE_AGENT_INBOUND_ID=1
PAYMENT_DEFAULT_PROVIDER=dummy
AUTO_SEED_DEMO_DATA=true
DEMO_NODE_AUTO_REGISTER=true
```

Случайные значения можно получить так:

```bash
openssl rand -hex 32
```

Для настоящего Telegram-бота укажите токен от BotFather:

```dotenv
BOT_TOKEN=123456789:НАСТОЯЩИЙ_ТОКЕН_ОТ_BOTFATHER
```

Если токена пока нет, не запускайте сервис `bot`. Остальные компоненты и
административная панель работают без обращения к Telegram.

Проверьте, что `.env` игнорируется Git:

```bash
git check-ignore .env
```

Команда должна вывести `.env`. Никогда не добавляйте этот файл в commit.

## 4. Чистая сборка

```bash
docker compose build --no-cache
```

Сборка устанавливает только зависимости из hash-pinned lock-файлов и выполняет
`pip check` внутри образа.

## 5. Запустить миграцию и основные сервисы

Сначала база, Redis, node-agent и одноразовая миграция:

```bash
docker compose up -d postgres redis node-agent migrate
docker compose ps -a
docker compose logs --tail=100 migrate
```

У `migrate` должен быть статус `Exited (0)`.

Затем API, worker и Prometheus:

```bash
docker compose up -d api worker prometheus
```

Если в `.env` находится настоящий `BOT_TOKEN`, запустите Telegram-бот:

```bash
docker compose up -d bot
```

Итоговое состояние:

```bash
docker compose ps -a
docker compose logs --tail=100 api worker node-agent bot
```

API, worker, node-agent, PostgreSQL, Redis и Prometheus должны работать;
`migrate` должен быть успешно завершён. Bot должен работать только с действительным
Telegram-токеном.

## 6. Автоматически проверить запущенный стек

```bash
curl -fsS http://localhost:8080/health/live
curl -fsS http://localhost:8080/health/ready
curl -fsS http://localhost:8090/openapi.json >/dev/null
curl -fsS http://localhost:9090/-/ready
```

Ожидаемые ответы API:

```json
{"status":"ok"}
{"status":"ready"}
```

Проверка версии схемы и Redis:

```bash
docker compose exec -T postgres \
  psql -U shopbot -d shopbot -tAc 'SELECT version_num FROM alembic_version'

docker compose exec -T redis redis-cli ping
```

Ожидается:

```text
20261215_0023
PONG
```

Проверка административного API — подставьте свой `ADMIN_API_TOKEN`:

```bash
curl -fsS \
  -H 'X-Admin-Token: ВАШ_ADMIN_API_TOKEN' \
  http://localhost:8080/admin/tariffs

curl -i -fsS \
  -H 'X-Admin-Token: ВАШ_ADMIN_API_TOKEN' \
  'http://localhost:8080/admin/nodes?limit=50&offset=0'
```

Во втором ответе должны присутствовать заголовки `X-Page-Limit: 50`,
`X-Page-Offset: 0` и `X-Has-More`.

## 7. Проверить административную панель вручную

1. Откройте `http://localhost:8080/admin-ui`.
2. Введите `ADMIN_API_TOKEN` из `.env`.
3. Убедитесь, что открывается Dashboard и нет красных ошибок загрузки.
4. Перейдите по разделам «Тарифы», «Серверы», «Узлы», «Платежи»,
   «Подписки», «VPN-конфиги» и «Задачи».
5. Создайте тестовый тариф.
6. Создайте тестовый сервер с уникальным именем и host.
7. Создайте выключенный тестовый узел (`is_enabled=false`).
8. Создайте endpoint для тестового сервера.
9. Повторите создание с тем же уникальным полем: панель должна показать конфликт,
   API должен вернуть `409`, а не `500`.
10. Если записей больше 50, проверьте кнопки «Назад» и «Вперёд».

Для проверки только конкурентного создания по `CHANGE-12` используйте отдельный
файл [`CHANGE12_CHECKLIST_RU.md`](CHANGE12_CHECKLIST_RU.md).

## 8. Проверить Telegram-бота

Этот шаг требует настоящий `BOT_TOKEN` и доступ в интернет.

```bash
docker compose up -d bot
docker compose logs -f bot
```

В Telegram отправьте боту:

```text
/start
/menu
/plans
/status
/instructions
/help
```

Проверьте открытие меню и тарифов. Ошибка `Unauthorized` означает, что токен
неверный или отозван; это не исправляется пересборкой контейнера.

## 9. Полный pytest с настоящими PostgreSQL и Redis

Этот раздел нужен, если вы хотите локально повторить GitHub Actions и получить
ноль skipped. Тестовые контейнеры используют отдельные имена, порты и данные.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements/dev.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pip check
```

Запустите одноразовые тестовые сервисы:

```bash
docker run --rm -d \
  --name projectvpn-test-postgres \
  -e POSTGRES_DB=projectvpn_acceptance \
  -e POSTGRES_USER=shopbot \
  -e POSTGRES_PASSWORD=local-test-password \
  -p 127.0.0.1:55432:5432 \
  postgres:16-alpine@sha256:57c72fd2a128e416c7fcc499958864df5301e940bca0a56f58fddf30ffc07777

docker run --rm -d \
  --name projectvpn-test-redis \
  -p 127.0.0.1:56379:6379 \
  redis:7-alpine@sha256:e7723ff73d963f5cc6d9c4643ea3d989527a402a319239054e9472a7fb9219a2
```

Дождитесь готовности:

```bash
docker exec projectvpn-test-postgres \
  pg_isready -U shopbot -d projectvpn_acceptance
docker exec projectvpn-test-redis redis-cli ping
```

Используйте только одноразовую БД. Тест миграции удаляет и заново создаёт
схему `public`. Для него создайте две отдельные базы в тестовом контейнере.
`projectvpn_clean` служит для проверки установки с нуля, `projectvpn_migration`
содержит историю заказов и прав со схемы 0011. В CI сравниваются оба пути.
При отсутствии переменной `PROJECTVPN_CLEAN_TEST_DATABASE_URL` на локальной
машине они воспроизводятся последовательно в одной одноразовой базе.

```bash
docker exec projectvpn-test-postgres createdb -U shopbot projectvpn_migration
docker exec projectvpn-test-postgres createdb -U shopbot projectvpn_clean
```

Передайте адреса наборам тестов.

```bash
export TEST_DATABASE_URL='postgresql+asyncpg://shopbot:local-test-password@127.0.0.1:55432/projectvpn_acceptance'
export DATABASE_URL="$TEST_DATABASE_URL"
export REDIS_URL='redis://127.0.0.1:56379/0'
export PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL="$TEST_DATABASE_URL"
export PROJECTVPN_CHANGE03_TEST_DATABASE_URL="$TEST_DATABASE_URL"
export PROJECTVPN_CHANGE12_TEST_DATABASE_URL="$TEST_DATABASE_URL"
export PROJECTVPN_CLEAN_TEST_DATABASE_URL='postgresql+asyncpg://shopbot:local-test-password@127.0.0.1:55432/projectvpn_clean'
export PROJECTVPN_MIGRATION_0010_TEST_DATABASE_URL='postgresql+asyncpg://shopbot:local-test-password@127.0.0.1:55432/projectvpn_migration'

.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q src tests alembic
.venv/bin/python -m pip check
node --check src/shop_bot/apps/api/static/admin/assets/app.js
TZ=America/Los_Angeles node --test tests/*.test.cjs
```

На BASE-02 проходили 392 теста, в исходной версии `912d639` — 361.
[Порядок блокировок, восстановление очередей и проверка результата](docs/adr/0002-operation-contracts-ru.md) описаны в ADR 0002.

В ветке SUB-02 отдельно проверьте непрерывный срок, запланированный доступ, возврат, границы периодов и таблицы админки.

```bash
.venv/bin/python -m pytest -q tests/unit/test_subscription_access.py \
  tests/unit/test_reconciliation.py tests/integration/test_subscription_access_postgresql.py
node --test tests/admin_subscription_access.test.cjs
```

Для подписки с 1 января и продления 21 января 2027 года поле `expires_at` остаётся равным 31 января, а `access_until` равно 2 марта. Во время разрыва кабинет возвращает `subscription = null`, `vpn_configuration = null` и дату следующего старта в `next_starts_at`. Сверка должна отозвать действующий профиль и возобновить выдачу с начала следующего периода. В списке администратора `status` относится к подписке, а `access_status` отражает состояние права на текущий момент.

Полный прогон SUB-02 дал `417 passed, 6 failed` без пропусков. Все шесть падений относятся к `test_early_renewal_postgresql.py`. В тех версиях кабинет показывал оплаченный срок, а в модели XUI оставалась прежняя дата. На SUB-06 все шесть сценариев проходят. Проверки дат сохранены.

В SUB-03 проверяйте [хранение сроков и ревизий](docs/adr/0003-vpn-expiry-ru.md)
на тех же одноразовых сервисах. Отдельно проверяются обе интеграции, повтор
одного события в двух транзакциях, истечение аренды, возврат во время
обновления и защита от устаревшего ответа.

```bash
.venv/bin/python -m pytest -q tests/unit/test_vpn_expiry.py \
  tests/integration/test_vpn_expiry_postgresql.py \
  tests/integration/test_migration_0010_postgresql.py
```

Для SUB-04–06 выполните также проверки обеих интеграций и расхождений.
Используйте тестовые БД из этого раздела и Node.js 24.

```bash
.venv/bin/python -m pytest -q tests/unit/test_expiry_adapters.py \
  tests/unit/test_xui_client.py tests/integration/test_early_renewal_postgresql.py \
  tests/integration/test_expiry_delivery_postgresql.py
TZ=UTC node --test tests/*.test.cjs
```

Для проверки повторной выдачи, возврата, одновременных покупок и отказа очереди используйте то же изолированное окружение.

```bash
.venv/bin/python -m pytest -q tests/integration/test_change_acceptance_postgresql.py \
  tests/unit/test_task_mappers.py tests/unit/test_refund_lifecycle.py \
  tests/unit/test_operation_result.py tests/unit/test_recovery_outbox.py \
  tests/unit/test_node_task_recovery.py tests/unit/test_vpn_p0_races.py
```

Для PAY-01–05 проверьте пропущенное уведомление, повторное нажатие,
пагинацию возвратов, очередность операций и прерывание первой выписки.

```bash
.venv/bin/python -m pytest -q tests/contract/test_payment_lookup.py \
  tests/integration/test_payment_reconciliation_postgresql.py \
  tests/integration/test_payment_checks_postgresql.py \
  tests/integration/test_bot_payment_check_postgresql.py \
  tests/integration/test_refund_requests_postgresql.py \
  tests/integration/test_refund_scan_postgresql.py \
  tests/integration/test_finance_review_postgresql.py
TZ=UTC node --test tests/*.test.cjs
```

В рабочей базе эти тесты не запускать. Тестовые адаптеры не подтверждают поведение внешней XUI.

После проверки удалите только тестовые контейнеры:

```bash
docker stop projectvpn-test-postgres projectvpn-test-redis
unset TEST_DATABASE_URL DATABASE_URL REDIS_URL
unset PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL
unset PROJECTVPN_CHANGE03_TEST_DATABASE_URL
unset PROJECTVPN_CHANGE12_TEST_DATABASE_URL
unset PROJECTVPN_MIGRATION_0010_TEST_DATABASE_URL PROJECTVPN_CLEAN_TEST_DATABASE_URL
```

## 10. Остановка, обновление и удаление данных

### Бронирование и переход на другой тариф

1. Сохраните копию исходной базы. На изолированном стенде обновите схему
   командой `.venv/bin/python -m alembic upgrade head`. Проверьте
   `.venv/bin/python -m alembic current` и значение `20261215_0023`.
   Запускайте API, бота и worker из одной сборки.
2. Начните со значений из `.env.example`.

```dotenv
CAPACITY_RESERVATIONS_ENABLED=false
CAPACITY_NOTIFICATIONS_ENABLED=false
CUSTOMER_MESSAGES_ENABLED=false
CAPACITY_HOLD_MINUTES=15
CAPACITY_DIRECT_QUOTA=0
CAPACITY_MANAGED_NODE_IDS=[]
CAPACITY_REOPEN_SECONDS=60
```

3. В «Местах» проверьте свежесть данных, численность клиентов и фактическую квоту.
   Задайте `CAPACITY_DIRECT_QUOTA` только при подтверждённой ёмкости прямой панели.
   В `CAPACITY_MANAGED_NODE_IDS` включайте только узлы, все клиенты которых
   учитываются сервисом. Остальные получают консервативную оценку занятости.
   Синхронизацию срока включайте для проверенного маршрута по инструкции ниже.
4. На стенде установите `CAPACITY_RESERVATIONS_ENABLED=true`. Перезапустите
   API, worker и бота. Бот предложит выбор локации и предварительное подтверждение
   смены тарифа. Убедитесь, что дежурный видит очередь и может поставить продажи на паузу.
   Настройка `CAPACITY_NOTIFICATIONS_ENABLED=true` разрешает реальную отправку
   через Telegram. Для изолированного запуска оставьте её выключенной.
5. Для приостановки новых покупок используйте кнопку «Приостановить» у узла.
   Сохраняйте обработку оплаченных заказов, возвратов и будущих переходов.
   Понижение ревизий 0020–0023 с потерей истории блокируется. Не очищайте
   таблицы ради отката. Используйте совместимую сборку и сохранённую копию.

### Обновление схемы и проверка платежей на отдельном стенде

1. Сохраните резервную копию и проверьте восстановление. Остановите
   обработчики записи, включая бота и worker. До обновления оставьте
   `VPN_EXPIRY_MODE=off`, все пять переключателей ниже выключенными.
   На копии базы выполните `.venv/bin/python -m alembic upgrade head` и
   `.venv/bin/python -m alembic current`. Ожидается `20261215_0023`.
   Версия 0015 связывает существующие проводки с внешними операциями.
   Неоднозначные записи проверьте в «Сверке». Сохраните исходные суммы,
   число заказов и оплаченных периодов для сравнения до и после обновления.
2. Запустите API и worker одной версии. Сначала проверьте без внешних
   запросов, как открывается карточка из очереди, работает поиск и
   фиксируются действия сотрудника. Для локального отчёта включите только
   `PAYMENT_REPORTS_ENABLED`. Общие настройки по умолчанию приведены ниже.

```dotenv
PAYMENT_RECONCILIATION_ENABLED=false
PAYMENT_INVOICE_REPLAY_ENABLED=false
PAYMENT_REFUND_SCAN_ENABLED=false
PAYMENT_REPORTS_ENABLED=false
PAYMENT_STATEMENT_ENABLED=false
PAYMENT_CHECK_MAX_ATTEMPTS=24
```

3. Для проверки внешнего API используйте отдельный тестовый магазин
   ЮKassa и тестового бота. Включайте по одному чтение состояния заказа,
   поиск возвратов и сравнение с выпиской. После каждой смены параметров
   перезапустите API и worker. При отсутствии уведомления нажмите
   «Проверить оплату» несколько раз на одном заказе. Убедитесь, что после
   ответа провайдера созданы одна проводка и один период. Сопоставьте
   фактическую готовность профиля с сообщением в боте. Параметр поддержки
   `BOT_SUPPORT_USERNAME` задаётся без `@`.
4. На тестовой операции убедитесь, что повторы частичного возврата
   игнорируются. Отдельно проверьте полный возврат, срок оставшихся периодов
   и отсутствие выдачи за покупку, полностью возвращённую заранее.
   Заявка в админке регистрирует решение сотрудника. Перечисление средств
   находится за пределами этой операции.
5. Если внешние вызовы нужны, оставьте восстановление создания счёта
   выключенным до отдельной проверки повтора исходного запроса в тестовом
   магазине. [Условия повтора, отчёты и ограничения](docs/adr/0005-payment-reconciliation-ru.md).
   Предупреждения дежурному видны в админке. Учитывайте, что имя ответственного
   вводится вручную при общем токене админки.

Для отключения фоновой сверки верните пять переключателей в `false` на
всех экземплярах и перезапустите обработчики. Уже принятые уведомления
и подтверждения должны быть обработаны. Сохраните очередь и открытые
расхождения. Переход с 0019 до 0014 проверяйте исключительно на копии.
Если сохранены действия, отчёты, состояние обхода или другая история,
миграции могут остановить откат. Не удаляйте эти записи для обхода защиты.
Используйте совместимую сборку или восстановление из резервной копии
с обязательной сверкой заказов, платежей и возвратов за весь интервал.

### Проверка срока на отдельном стенде

1. Сохраните копию исходной БД и проверьте восстановление. Остановите
   обработчики записи. До обновления установите `VPN_EXPIRY_MODE=off`.
   Примените `.venv/bin/python -m alembic upgrade head` в окружении стенда
   и проверьте `.venv/bin/python -m alembic current`. Ожидается `20261215_0023`.
2. Запустите API и worker из одной сборки. Для маршрута через агент проверьте
   версию 1.1.0, наличие `read_client_expiry`, `update_client` и соответствие
   `NODE_AGENT_INBOUND_ID` исходной выдаче. Для прямого пути нужен `PANEL_MODE=xui`,
   для агента на тестовом узле нужен `NODE_AGENT_RUNTIME_MODE=xui`. С
   `stub` проверяется только модель.
3. Начните с чтения на одном тестовом узле. Укажите его внутренний числовой
   ID вместо примера и примените одинаковые настройки к API и worker.
   Для отдельной прямой панели используйте `VPN_EXPIRY_DIRECT=true` и
   пустой список узлов. Этот переключатель охватывает всю прямую панель.

```dotenv
VPN_EXPIRY_MODE=report
VPN_EXPIRY_NODE_IDS=[1]
VPN_EXPIRY_DIRECT=false
VPN_EXPIRY_READS_PER_MINUTE=12
VPN_EXPIRY_REPAIRS_PER_MINUTE=2
```

4. В админке выберите активную конфигурацию. Нажмите «Сверить», укажите
   причину и сравните оплаченный срок с датой на панели и временем чтения.
   Обратите внимание на UTC. В режиме отчёта сверка записывает наблюдения
   в БД. Обычная выдача и отзыв по подписке продолжают работать.
5. Если совпали точка подключения, UUID, срок и счётчики, смените режим
   на `repair` на том же стенде и перезапустите API и worker. На тестовом
   профиле проверьте слишком раннюю и слишком позднюю даты. Действие
   «Повторить» требует причины и свежего чтения. После исправления повторная
   сверка должна показать совпадение без создания новых заданий.
   Для связи с поддержкой можно задать `BOT_SUPPORT_USERNAME` без `@`.
6. Проверьте новое соединение после прежней границы, укорочение срока
   при возврате и отзыв. Учитывайте
   [особенность последнего клиента на входе](docs/adr/0004-vpn-expiry-delivery-ru.md).
   Решение о включении следующих групп принимайте по результатам проверки
   каждой группы. В проверенном пакете синхронизация по умолчанию выключена.

`GET /admin/vpn-expiry/metrics` возвращает общие показатели базы. Сравните
`mismatches`, `unverified`, `errors`, количество незавершённых заданий `queued`
и возраст самого старого `oldest_seconds`. `retries` и `failed` учитывают
историю заданий. Квоты сверки общие для ручных и фоновых действий, включая
несколько worker. Единица чтения соответствует сверке одного профиля и может
включать несколько HTTP-запросов. Квота исправлений ограничивает постановку
заданий по результатам сверки. Задания по оплате и их повторы учитываются
отдельно. Для запрета изменений срока используйте `report` или `off`.

По умолчанию сканирование запускается каждую минуту. За раз выбирается
до 100 кандидатов. Обычные профили проверяются с интервалом от 6 часов,
приоритетные — от 5 минут, ближайшими считаются сроки в пределах 24 часов.
При больших объёмах фактическое время полного обхода зависит от квоты.
Аренда задания длится 120 секунд. Для временных ошибок предусмотрено
до 5 попыток с начальной задержкой 10 секунд.

**Остановка и откат.** Остановите старые обработчики и дождитесь завершения
начатых запросов. Переключите синхронизацию в `off` на всех экземплярах.
Задания сохраняются в PostgreSQL. Отложенные задания при возобновлении
снова проверяют оплаченный срок. Если требуется откат схемы, проверьте его
на копии. Только после безопасного перехода к 0014 команда
`alembic downgrade 20261212_0013` удалит позицию обхода,
минутные счётчики и индексы сверки. Задания и наблюдения сохранятся.
Переход на 0012 заблокирован при наличии связей с журналом агента или
подтверждений, которые нельзя выразить в прежней точности. Сохраните историю
и используйте сборку, совместимую с фактической схемой. Старшие и младшие
ревизии приложения проверяют свой `head` при запуске.

### Исторический переход с 0011 на 0012 в сборке SUB-03

1. Остановите обработчики записи, дождитесь завершения активных заданий.
   При работающей БД сохраните проверяемую резервную копию. Сверьте
   количество профилей и платежей. Пример команды копирования приведён ниже.
2. Оставьте запущенным только PostgreSQL. Из сборки SUB-03 выполните
   `alembic upgrade head` и дождитесь успешного выхода. Перенос использует
   единый момент UTC и порции по 1000 ID в одной транзакции. До фиксации
   сохраняются блокировки DDL. При прерывании транзакция откатится.
   Повторное заполнение добавляет только отсутствующие строки.
3. До запуска сервисов проверьте версию, полноту переноса, количества
   наблюдений и заданий. Сразу после первого перехода ожидаются версия
   `20261212_0012`, ноль пропущенных профилей, ноль наблюдений и ноль заданий.
   Сравните суммы и количество заказов со снимком до миграции.

```sql
SELECT version_num FROM alembic_version;
SELECT count(*) AS missing FROM vpn_configurations v
LEFT JOIN vpn_expiry_states e USING (vpn_configuration_id)
WHERE e.vpn_configuration_id IS NULL;
SELECT status, count(*), count(observed_at) AS observed
FROM vpn_expiry_states GROUP BY status;
SELECT count(*) AS tasks FROM vpn_expiry_tasks;
SELECT currency, status, count(*), sum(amount_minor)
FROM payment_orders GROUP BY currency, status;
```

4. Запустите Redis, агент, API и worker из одной сборки. Проверьте
   `/health/ready`, журнал запуска worker и результаты тестовой выдачи.
   Подключайте бота последним. Изменение срока в XUI остаётся выключенным.

**Откат.** Остановите запись. Сборка с 0011 откажется работать на 0012.
Команду `alembic downgrade 20261212_0011` выполняйте из новой сборки.
Она разрешена, пока в БД есть только восстанавливаемые расчётные снимки.
При наличии заданий, наблюдений, ревизий или ошибок защитная проверка
отклонит откат. Сохраните данные, оставьте совместимую сборку на 0012
и подготовьте исправление. Восстановление резервной копии проверяйте
отдельно с учётом всех поступивших после неё платежей. После успешного
отката проверьте версию и данные перед возвратом сборки 0011.

### Общие команды Docker Compose для изолированной копии

Остановить проект, сохранив PostgreSQL volume:

```bash
docker compose down
```

Обновить проект и снова применить миграции:

```bash
git switch codex/qa-01-upgrades
git pull --ff-only origin codex/qa-01-upgrades
docker compose build --no-cache
docker compose up -d postgres redis node-agent migrate
docker compose up -d api worker prometheus
docker compose up -d bot
```

Полностью удалить локальные данные проекта:

```bash
docker compose down --volumes --remove-orphans
```

Команда с `--volumes` необратимо удаляет локальную базу ProjectVPN. Не запускайте
её на нужных данных без резервной копии.

Резервная копия PostgreSQL:

```bash
docker compose exec -T postgres \
  pg_dump -U shopbot -d shopbot -Fc > projectvpn-backup.dump
```

## 11. Что изменить перед production

Локальные `stub` и `dummy` предназначены только для разработки. Перед реальным
развёртыванием необходимо:

1. поставить `APP_ENV=production`;
2. заменить все `change-me`, демонстрационные и локальные секреты;
3. выбрать и настроить настоящий платёжный провайдер;
4. настроить настоящий XUI/panel и положительный числовой `NODE_AGENT_INBOUND_ID`;
5. отключить `AUTO_SEED_DEMO_DATA` и `DEMO_NODE_AUTO_REGISTER`;
6. использовать настоящий Telegram token;
7. настроить HTTPS/reverse proxy, резервные копии и мониторинг;
8. выполнить отдельный staging smoke платежа, выдачи и отзыва VPN.

Production validator намеренно не даст стартовать с dummy/stub и очевидными
placeholder-секретами.

## 12. Если что-то не запускается

Сначала соберите диагностику:

```bash
docker compose ps -a
docker compose logs --tail=200 migrate api worker bot node-agent postgres redis
curl -i http://localhost:8080/health/live
curl -i http://localhost:8080/health/ready
```

Частые причины:

- `Unauthorized` у bot — неверный `BOT_TOKEN`;
- `health/ready = 503` — база, Redis или схема ещё не готовы;
- `migrate` завершился не с кодом `0` — изучите его лог до запуска worker;
- `_IncludedRouter` — используется старый образ; выполните
  `docker compose build --no-cache` из нужной ветки;
- порт `8080`, `8090` или `9090` занят другим процессом;
- пароль в `POSTGRES_PASSWORD` не совпадает с паролем внутри `DATABASE_URL`.

Автоматический эталон всех проверок находится в
`.github/workflows/final-acceptance.yml`.
