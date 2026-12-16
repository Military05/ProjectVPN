# Итоговый отчёт о реализации и acceptance

## 16 декабря 2026 — исходное меню VPN, веб-панель Soter и передача проекта

Исходный клиентский интерфейс Soter VPN развёрнут внутри раздела VPN действующей Family. Боту на Яндексе соответствует `35a533b`. Повторно проверен учебный цикл четырёх покупателей с имитатором оплаты, отключением API и сверкой возврата. Платёжный контур Family готовится отдельно. Панель Soter в браузере использует существующий вход Family. Иконка `dbf9078` установлена и проверена в Chrome. Учебный кабинет на Mac запущен и открыт на меню VPN первого покупателя.

[История решений, коммитов и установок](docs/family/HISTORY_RU.md) · [Что необходимо для платного старта](docs/family/LAUNCH_RU.md) · [Готовность 164 из 341 и 143 из 147](docs/family/PROGRESS_RU.md) · [Полный план](docs/family/FULL_PLAN_RU.md).

## 16 декабря 2026 — Soter и проверка восстановления

Сверены исходный архив от 12 декабря, история Git и весь реестр. В ветке `codex/family-integration` сохранены установка Soter, порядок отката и [состояние выпуска](docs/family/RELEASE_RU.md). Закрытая панель доступна через вход Family.

Непрерывный архив ProjectVPN принимает сжатый WAL в Нидерландах через зашифрованный Borg. Первая рабочая точка подтверждена 16 декабря в 10:30:25 UTC и восстановлена на Mac за 12,24 секунды, с проверкой точной позиции WAL. Также повторено восстановление свежей логической копии. По решению владельца накопление 14 суток истории продолжается после первого выпуска. [Руководство по архиву](docs/ops/ARCHIVE_DEPLOY_RU.md).

## 15 декабря 2026 — объединение с Family

Отдельная ветка `codex/family-vpn-beta` от `1857aee`. Выполнены FAM-00…07 [плана версии 2](docs/family/PLAN_RU.md). В локальном интерфейсе работает один вход, включая поддержку, заказы, уведомления и панель сотрудника. История расчётов остаётся раздельной. [Результаты четырёх сценариев и отключения API](docs/family/ACCEPTANCE_RU.md). [Запуск](docs/family/START_RU.md).

В [реестре](docs/family/tasks.csv) сохранены исходные 341 пункт и предыдущие отметки. Шесть внешних условий для пилота открыты. На этапе учебной беты размещение ещё планировалось. [Текущее размещение](docs/family/MOVE_RU.md).

## 15 декабря 2026 — обязательная часть закрытой беты

Ветка `codex/qa-01-upgrades`. Сборка приложения в CI `dd9b69b`. Схема `20261215_0023`.

Владелец выбрал учебный режим. Приём настоящих платежей, запуск внешнего бота и согласование условий платного пилота отложены. На Mac доступны сводка закрытой группы, режим последней минуты, четыре учебных покупателя и настоящий диалог через обработчики aiogram с локальными ответами. Для внешнего контура добавлен [отдельный вход по HTTPS](docs/ops/PILOT_GATEWAY_RU.md). Профиль начинается с паузы. Запуск Telegram отделён от старта сервисов. На выделенной 3x-ui 2.8.11 проверен отзыв последнего клиента перед выдачей следующему. Возможность такого удаления выключена за пределами тестового режима. Эти изменения готовят OPS-06.01 и QA-02.01. Оба пункта ждут подтверждения с внешними сервисами.

[Запуск на Mac](docs/ops/BETA_RU.md) · [Результаты T01–T18](docs/ops/BETA_ACCEPTANCE_RU.md) · [Ограничения выпуска](docs/ops/PILOT_RU.md).

Для закрытой беты выполнено ещё 17 пунктов. Всего 141 из 147 обязательных пунктов (95,9%), 160 из 341 (46,9%) по плану. Каждый пункт имеет одинаковый вес. Этот счётчик отражает выполнение работ, а допуск людей и платежей требует отдельного решения.

- OPS-02.05 и OPS-04.05. Переключение на проверенную копию, сверка с локальной панелью, обработка учебной тревоги через Prometheus, Alertmanager, Grafana и административный API.
- QA-01.02 и QA-02.02–05. Индексы и миграция на 100 000 подписок, матрица двух маршрутов выдачи, проверка клиентом и помощь по номеру заказа.
- QA-03.01–06. Измерение ступеней нагрузки и возврат 12 заданий после полной потери тестовой очереди.
- QA-04.01. В [карточке выпуска](docs/ops/PILOT_RU.md) записан дежурный — владелец ProjectVPN. [Изолированная сборка и запуск контейнеров](https://github.com/Military05/ProjectVPN/actions/runs/49618351039) прошли. Внешний канал оповещений пока не проверен.
- QA-04.04–06. Пауза с принятием инцидента, сохранение оплаченных прав после отката и добавление одной учебной группы после сверки.

Открыты OPS-01.03, OPS-02.06, OPS-06.01, QA-02.01 и QA-04.02–03. Результаты более ранних этапов ниже приведены на дату соответствующей проверки.

## 15 декабря 2026 — запуск изолированной беты

- [Запуск](docs/ops/BETA_RU.md) поднимает отдельные PostgreSQL и Redis, API, worker и учебный кабинет. Режим тестового Telegram включается отдельным профилем.
- Участники ограничены списком в боте и API. Тестовая кнопка доступна только владельцу заказа с симулятором оплаты и двумя учебными адаптерами.
- Два заказа с повторами дали два финансовых эффекта и два последовательных периода, один профиль и одно задание выдачи. Пауза заблокировала нового покупателя, принятый заказ исполнен. Перезапуск сохранил оба периода.
- Локальные 3x-ui и Xray с двумя независимыми маршрутами показали отказ новых соединений через 6,26 и 6,29 с после срока. Действующий контрольный профиль остался доступен. Точность до секунды не обещается.
- Внешняя приёмка и открытие реальных продаж остаются отдельными этапами.

## 15 декабря 2026 — кабинет, подтверждение покупки и QR

Код `48bb62c` и `ca1ef15`. [Действия клиента и границы проверки](docs/ops/BOT_RU.md).
Закрыты BOT-01.01–05, BOT-02.01–04 и BOT-03.03. Итого 143 из 341 (41,9%).
Из обязательных пунктов P0 выполнено 124 из 147 (84,4%), по P1 — 19 из 126 (15,1%).

Проверены сохранение цены, отсутствие повторной брони и выдача каждой записи
из 120 заказов и 120 периодов только владельцу. На синтетических данных QR
расшифрован Core Image до исходной строки. Реальные устройства и оплата
не использовались. Проверка импорта на пяти платформах остаётся открытой.
[Порядок запуска](LOCAL_RUNBOOK_RU.md) указывает опубликованную ветку.

## 15 декабря 2026 — сообщения и напоминания

Ветка `codex/qa-01-upgrades`. Коммит `c0329d1`. Схема `20261215_0023`.
Приняты локально MSG-01.01–05 и MSG-02.01–04. Закрыто 133 из 341 (39,0%),
из них 124 P0 и 9 P1. [Включение и ограничения](docs/ops/NOTIFICATIONS_RU.md).

На двух БД проверено обновление до 0023. Подтверждены восстановление очереди,
защита от повтора после потери ответа, сохранение возвратов и отмена старых
напоминаний при продлении. Реальных сообщений не было. MSG-02.05 остаётся
открытой до подключения источников данных о трафике и переносах.

## 15 декабря 2026 — сохранность данных и помощь по заказу

Ветка [codex/qa-01-upgrades](https://github.com/Military05/ProjectVPN/tree/codex/qa-01-upgrades).
Изменения `598cbe0` и `0ac9c43`. [Карточка стенда и 18 сценариев](docs/ops/PILOT_RU.md).
Закрыты QA-01.01 и QA-01.03–05. Итого 124 из 341 (36,4%) и 124 из 147 P0 (84,4%).
Пункты считаются с одинаковым весом. Готовность внешнего пилота оценивается отдельно.

- Два пути до `20261212_0022` совпали по столбцам, индексам, ограничениям
  и триггерам. Сверены сохранность возврата и очереди, повторное обновление,
  исходные контракты API, имена заданий, регистрация прежних кнопок
  и отказ от изменения срока при отсутствии возможности у агента.
- В CI настроены проверки на двух БД и контроль ревизии. Полный процесс CI
  не запускали. Замер блокировок на целевом объёме остаётся в QA-01.02.
- В рамках QA-02.04 добавлены черновик с номером заказа и защищённая
  карточка в разделе «Платежи». Изолированно проверены отказ без доступа
  и отсутствие повторного запроса к поставщику. Общение с реальным
  сотрудником и закрытие обращения не проверены, пункт остаётся открытым.

## 15 декабря 2026 — остановка, обновление и приостановка продаж

Локальная ветка `codex/ops-05-shutdown`. Код `8131530` и `c38090c`.
Закрыто 120 из 341 пункта (35,2%), включая 120 из 147 обязательных (81,6%).
В этот этап вошли OPS-05.01–05 и OPS-06.02–05. Все пункты имеют одинаковый вес.

- При завершении процессы перестают принимать работу и закрывают свои ресурсы.
  Для счёта с неизвестным результатом сохраняется необходимость сверки.
- [Обновление и действия при аварии](docs/ops/DEPLOYMENT_RU.md) описывают
  профили, ограничения, запуск, паузу с продлением и возврат совместимой версии.
- На одной локальной базе `20261212_0022` прежний API сменился новым и вернулся.
  Пауза заблокировала покупку до выставления счёта. Прошли продление и последующая
  покупка. После возврата осталось три заказа и три попытки без повторов.
  Запустился и остановился worker, принята и закрыта контрольная тревога.
- Проверены прерывание операций со счётом и согласованность двух профилей
  с вымышленными параметрами. Полный набор проверок не запускался.

OPS-06.01 открыт до проверки реальных адресов и интеграций. Также остаются
OPS-01.03, OPS-02.05, OPS-02.06 и OPS-04.05. Внешнего развёртывания,
списаний и отправки уведомлений сотрудникам или клиентам не было.

## 15 декабря 2026 — мониторинг и дежурство

Ветка `codex/ops-03-monitoring`. После кода `843fac3` и `f101bf4` закрыты
111 из 341 пунктов (32,6%) и 111 из 147 обязательных пунктов (75,5%).
OPS-03 добавляет историю по заказу и показатели обработки. OPS-04 включает
[четыре панели, правила и канал приёма тревог](docs/ops/MONITORING_RU.md).

В изолированном контуре прослежена выдача с подписанным запросом к агенту.
В метках нет номеров заказов и клиентов. Секрет, идентификатор профиля
и номер платежа провайдера отсутствовали в проверенных записях. Девять
синтетических тревог приняты и закрыты API. Повторы и опоздавшие сигналы
не создали дубликатов. Весь набор тестов не запускался.

OPS-04.05 открыт до проверки на реальных сервисах мониторинга и подтверждения
получения дежурным. Выкладки на сервер и внешней рассылки не выполнялось.

## 15 декабря 2026 — локальное резервирование и восстановление

Локальная ветка `codex/ops-01-recovery`. Код `f0d9fbe`, схема `20261212_0022`.
Закрыто 102 из 341 пунктов (29,9%), в P0 — 102 из 147 (69,4%).
Восемь новых локальных пунктов охватывают OPS-01.01–02, OPS-01.04–05
и OPS-02.01–04. [Инструкция для дежурного](docs/ops/RECOVERY_RU.md).

На изолированном PostgreSQL 16.2 восстановлены два заказа между пустой
базовой копией и третьим заказом. Получены один возврат и одна конфигурация.
Проверены журнал агента SQLite и пустая очередь Redis 7.4.2.
Внешние выгрузки смоделированы. Один поздний заказ передан в список
ручного разбора. Одна операция с неопределённым исходом требует сверки.
Потерянный сегмент WAL и просроченная точка обнаружены. Повторных действий
в платёжной системе, Telegram и панели не выполнялось.

OPS-01.03, OPS-02.05 и OPS-02.06 остаются открытыми. Для них нужны
независимое хранение, защищённый стенд переключения и повтор в другую дату.
Шаблоны служб, таймеров и правил подготовлены локально. Рабочие RPO и RTO
не подтверждены.

## 15 декабря 2026 — CAP-01–03 и PLAN-01

Локальная ветка `codex/cap-01-reservations`, схема `20261212_0022`.
Добавлено 23 пункта первого приоритета. Всего закрыто 94 из 341 (27,6%),
в P0 — 94 из 147 (63,9%). Проценты отражают число пунктов плана.

| Коммит | Что изменилось |
|---|---|
| `0c837c3` | Одна бронь на последнее место до обращения к провайдеру. Общая ёмкость адресов узла, явная квота прямой панели. |
| `c409242` | Очередь оплаченных заказов. Начало полного срока при подтверждении первой выдачи. |
| `9d342fb` | Управление продажами в «Местах», оповещения дежурного, ожидание или заявка на возврат, разовая компенсация подтверждённой задержки. |
| `792decb` | Предварительное согласование смены тарифа и локации. Перепроверка цены, версии, срока, оплаты и предыдущего профиля. |

Точечно проверены конкуренция за последнее место, шесть часов ожидания,
продление при полной загрузке, повторный выбор узла, остановка выдачи после
возврата, защита от повторной компенсации, переход с 20 днями остатка на 30 дней,
повторное согласование и смена локации после отзыва. Проверены обновление
и обратная миграция на изолированной PostgreSQL. Полный набор PAY-05 заново
не запускался. Фактических списаний, рассылок и изменений рабочих серверов не было.

[Решение и ограничения](docs/adr/0006-capacity-and-plan-ru.md) ·
[Настройки локального запуска](LOCAL_RUNBOOK_RU.md)

## 12 декабря 2026 — PAY-01–05, проверка платежей и возвратов

Локальная ветка `codex/pay-01-reconciliation`. Последний коммит с кодом
`b657f03`, схема `20261212_0019`. [Сверка и ограничения](docs/adr/0005-payment-reconciliation-ru.md)
и [порядок запуска на отдельном стенде](LOCAL_RUNBOOK_RU.md).

| Этап | Результат |
|---|---|
| PAY-01 · `69a3c7c` | Состояние из API провайдера и уведомление проходят через общее сохранение. Уникальность отдельно для доставки события и финансовой операции. Неверные реквизиты попадают в разбор. |
| PAY-02 · `3c9cf52` | Очередь незавершённых попыток хранится в PostgreSQL. В проверке 57 заказов обработаны двумя порциями, 50 и 7. Одновременно выполнялось до пяти запросов. |
| PAY-03 · `8d14805` | В боте есть история и кнопка «Проверить оплату». Заказы доступны владельцу. Повторные запросы объединяются, статус выдачи виден после оплаты. |
| PAY-04 · `7c2f79b` | Два возврата на 400 и 600 закрывают покупку на 1 000 минимальных единиц ровно один раз. Проверены дубли, оба порядка прихода денег и возврата, средний период из трёх и восстановление чтения страниц. |
| PAY-05 · `b657f03` | В админке есть поиск расхождений, история, назначение, повторная сверка и закрытие с основанием. Проверены уведомление дежурному, суточные итоги и восстановление с первого пропущенного дня после остановки воркера. |

На PostgreSQL 16.2 и Redis 7.4.2 прошли **558 тестов Python** без пропусков.
Сохранены 502 проверки SUB-06, добавлено 56. Проверены переходы схемы
0014–0019 и запрет отката с потерей истории. Все 10 тестов админки прошли
в UTC и America/Los_Angeles. В 196 608 сравнениях календаря расхождений нет.
Сохранены прежние 27 путей API, 9 путей агента и все прежние задания ARQ.
Добавлены 7 путей API, чтение истории на существующем пути и 3 задания
по расписанию.

Пять дополнительных сценариев на локальных 3x-ui v2.8.11 и Xray 26.2.6
прошли с настоящей очередью ARQ. При отсутствии уведомления десять
одновременных запросов бота привели к одному чтению платежа и выдаче
одного периода. Обе интеграции подтвердили новое подключение и сохранение
профиля после возврата 40 из 99 рублей на стенде. После остальных 59 рублей
отозван только исходный профиль. Через агент проверено восстановление
отложенного отзыва при обновлении устаревшего статуса узла.

Ответы ЮKassa смоделированы в памяти. Вызовы бота направлены во внутренний
API. Внешний тестовый магазин, Telegram и рабочие узлы не использовались.
Заявка на возврат сама не отправляет деньги. Уведомления дежурного видны
в админке, имя исполнителя вводится вручную. Фоновая сверка, повтор создания
счёта, поиск возвратов и отчёты по умолчанию выключены. Следующий раздел
начинается с CAP-01.01 и касается бронирования места до выставления счёта.

## 12 декабря 2026 — SUB-04–06, продление и проверка срока

Локальная ветка `codex/sub-04-expiry-sync`, проверенный код `8f27214`,
схема `20261212_0014`. [Как устроена доставка и сверка](docs/adr/0004-vpn-expiry-delivery-ru.md).
[Режимы работы, тесты и откат](LOCAL_RUNBOOK_RU.md).

- Все 502 теста Python прошли на PostgreSQL 16.2 и Redis 7.4.2, без пропусков.
  Сохранились все 439 тестов SUB-03, добавились 63. Прошли все шесть прежних
  проверок раннего продления. Срок текущего периода остаётся 31 января,
  непрерывный доступ и срок панели совпадают 2 марта 2027 года.
- Сохранены 24 пути API и 7 путей агента. Добавлены три операции админки,
  две операции агента и необязательное поле `expiry_sync` для кабинета.
  Прежние имена заданий и расписания ARQ сохранены.
- Прошли 6 проверок админки и 196 608 сравнений с эталонным календарём.
  Отдельно проверены выборка на 100 000 профилей, откат с 0014 на 0013
  и повторное обновление с сохранением незавершённых заданий.
- На изолированном стенде с 3x-ui v2.8.11 и Xray 26.2.6 выполнены два
  дополнительных сценария с реальной очередью ARQ. Прямой путь и Node Agent
  1.1.0 в процессе теста выполнили по 19 заданий без ошибок. Кабинет, БД
  и панель подтвердили один срок. Новое локальное подключение с тем же
  UUID прошло через 12 секунд после прежней границы, трафик сохранился.
  Расхождения в +5 и −3 дня в режиме отчёта не вызвали записи. В режиме
  исправления каждое устранено один раз. Проверены второе продление,
  частичный и полный возвраты, сокращение срока и отключение одного
  клиента при сохранении доступа другого.

**По умолчанию синхронизация выключена.** Для проверки на следующем стенде
сначала нужен `report` на явно выбранном маршруте. В `off` автоматического
продления на панели нет. На 3x-ui v2.8.11 последний клиент входа отключается,
физическое удаление требует отдельного подтверждения.

Платёжные события синтетические. Изменений на рабочих узлах нет. Docker,
GitHub Actions, Telegram и внешний платёжный провайдер на этой ветке
не проверялись. Следующий раздел плана — PAY-01, сверка платежей и возвратов.
Ниже приведена история предыдущих версий.

## 12 декабря 2026 — SUB-03, локальная проверка

[Хранение сроков и ревизий](docs/adr/0003-vpn-expiry-ru.md) реализовано в ветке
`codex/sub-03-expiry-state`. Отправка новых операций в панель выключена.
[Схема 0012 и откат](LOCAL_RUNBOOK_RU.md) проверены на PostgreSQL 16.2.
На 10 000 синтетических профилей с 30 000 смежных оплаченных периодов
все цели совпали, наблюдений и заданий при миграции не создавалось.
Старая сборка отклоняет 0012. После допустимого отката проверка схемы
старой версии прошла. Если есть история, откат блокируется.

На Python 3.12.14 с Redis 7.4.2 прошли 433 из 439 тестов. До изменений
на `50eafb1` проходили 417 из 423. В обоих случаях 6 падений с теми же
сообщениями, без ошибок запуска и пропусков. Все 16 новых проверок прошли.
Прежние 24 пути API, 7 путей агента и задания ARQ сохранены. Три проверки
админки и 196 608 сравнений с календарём прошли.

**Состояние на SUB-03.** В тестовой модели при раннем продлении
срок на панели остаётся 31 января вместо 2 марта 2027 года.
Это исправлено в SUB-04 и SUB-05. Реальную XUI, Docker и GitHub Actions
для этой ветки не проверяли.

## 12 декабря 2026 — повторная сверка CHANGE-01…16

Исходники требований: «Решения проблем(6)», разделы 5, 8–10, и
`HANDOFF_NEXT_CHAT_RU (1)(2).md` от 7 сентября. Handoff описывал промежуточный
ZIP. Проверка начата с `main` на `ccb1b4a`: после `6572661` менялись только
настройки GitHub Pages. Ниже перечислены расхождения, найденные после сентябрьской приёмки.

| CHANGE | Что проверено или исправлено |
| --- | --- |
| 01 | Оба runtime используют общие функции health/capabilities. Тесты проверяют XUI inbound в настройках и отклонение запроса с неверным inbound до обращения к XUI. |
| 02 | Новые узлы сразу получают строку статуса, старые без строки — при миграции 0011. Опрос при запуске и по настройке интервала (60 с); предел свежести (180 с) применяется отдельно. Ручной и фоновый опросы используют один протокол блокировки. При сбое сохраняются последнее успешное время и телеметрия. Запоздалый результат после смены владельца отбрасывается. |
| 03–04 | Прежние проверки последнего места, выбора узла, повторных операций и очистки перед заменой прошли. |
| 05 | Новый тест: 100 000 действующих подписок с VPN в PostgreSQL, 0 заданий на исправление, параллельный запуск получает `already_running`. |
| 06–08 | Проверены миграция журнала, сохранение старых событий, retirement и зависимости с хешами. |
| 09 | В metadata убран старый глобальный индекс. Дедупликация только по паре (провайдер, ключ). На схеме 0008 конфликт другого провайдера откатывает приём и возвращает HTTP 503 для повтора; с 0009 одинаковые ключи независимы. Уточнены порядок блокировок и проверка привязки попытки, включая возврат. Поздний FAILED после PAID помечается ignored с причиной. |
| 10–12 | Прошли проверки повтора заказа, пагинации и конкурентного создания. Дополнительно проверены три страницы по 50 одновременных заказов в PostgreSQL. |
| 13 | Удалены только задания из изолированной тестовой очереди Redis; повторная доставка платежа восстановлена из PostgreSQL. |
| 14–15 | Проверки конфигурации Compose: локальный порт Prometheus, внутренний адрес для сбора метрик, зависимости от миграции и готовности сервисов. Новый head — `20261212_0011`. |
| 16 | Типизированная заявка на опрос, проверка ответа и границ ёмкости. Намеренно отложенные изменения архитектуры из исходного ТЗ остаются за пределами списка. |

**Проверки этой версии:** Python 3.12, PostgreSQL 16.2, Redis 6.2.14:
`361 passed, 0 skipped` (раньше 337), три предупреждения об устаревших API.
Включены 100 узлов при лимите 10 одновременных запросов, конкурирующие PAID/FAILED
и PAID/PAID, миграция с 0006 через 0008, 0009, 0010 до 0011, повторный upgrade и
отдельный чистый `alembic upgrade head`. Успешны `compileall`, `pip check`,
`node --check`, `git diff --check`. Сценарии: `tests/integration/test_change_acceptance_postgresql.py`,
`tests/integration/test_migration_0010_postgresql.py`, `tests/unit/test_node_polling.py`.
Docker Compose проверяется отдельным заданием [GitHub Actions](https://github.com/Military05/ProjectVPN/actions/workflows/final-acceptance.yml);
сентябрьские результаты ниже относятся к предыдущей версии.

## Сентябрь 2026 — история реализации

### Готово

- XUI inbound contract: при `NODE_AGENT_RUNTIME_MODE=xui` значение `NODE_AGENT_INBOUND_ID` проверяется как положительное целое; добавлено свойство `node_agent_xui_inbound_id`.
- `XuiNodeRuntime` больше не наследуется от stub runtime; runtimes реализуют общий Protocol независимо.
- Добавлен authenticated `GET /agent/snapshot`; клиент использует fallback только при 404/405 и выполняет legacy health/capabilities/status параллельно с ограничением в три запроса.
- Некорректный XUI `inbound_id` отклоняется до вызова XUI.
- Добавлены поля health/probe lease/capacity в SQLAlchemy metadata и expand migrations 0007/0008, contract migration 0009.
- Добавлены immutable `audit_events`, `maintenance_leases`, `AuditRepository` и UoW wiring.
- Завершён `CHANGE-03`: `NodeAvailabilityPolicy` является единственным владельцем business-семантики availability; UNKNOWN/OFFLINE/stale/disabled/full node fail closed, а DEGRADED участвует только при отсутствии доступных ONLINE node.
- Weighted selection использует настоящий вес, deterministic endpoint tie-breaker и не умножает вес node при нескольких endpoints. Repository возвращает только факты, а legacy `get_first_enabled_endpoint()` ограничен panel-only endpoints и больше не решает Node availability.
- DB-authoritative capacity вычисляется как `max(reported_active_clients, local_reserved_clients)`. Локальный резерв считает все VPN configurations node в состояниях `PROVISIONING`, `ACTIVE`, `FAILED`, `REVOKING`, `REVOKE_FAILED`, включая endpoints того же node.
- `ProvisionVpn` после weighted выбора блокирует выбранную строку `nodes` через `SELECT ... FOR UPDATE`, затем отдельным statement повторно читает health/freshness/capacity и только после успешной проверки вставляет `PROVISIONING` configuration и NodeTask в той же UoW-транзакции. В production существует один writer создания VPN configuration, и он проходит через этот locking contract.
- При исчерпанной capacity возвращается точный `{"status":"waiting_for_node_capacity"}` без configuration, task, audit event и enqueue. Два provisioner разных subscriptions не могут одновременно зарезервировать последний slot.
- `DispatchNodeTask._prepare()` проверяет authoritative health до `start_attempt()`: недоступный node оставляет task в `PENDING`, не увеличивает attempts, не создаёт attempt row, не выполняет HTTP и переносит `next_retry_at` на `NODE_UNAVAILABLE_RETRY_SECONDS`. Для provision требуется enabled+fresh+ONLINE/DEGRADED; revoke допускает disabled node, но по-прежнему требует fresh reachable health.
- Health sync переведён на bounded worker pool, per-node completion timestamp и probe token fencing; успешные task operations больше не меняют node health.
- Payment event lookup переведён на `(provider, event_key)` без поиска чужого события по одному ключу; `PaymentAttempt.apply_provider_status()` стал monotonic и возвращает `APPLIED/DUPLICATE/STALE`; ProcessPayment перечитывает attempt после блокировки order.
- Завершён `CHANGE-04`: физическая Node VPN operation однозначно определяется кортежем `(vpn_configuration_id, operation, vpn_generation)`, а panel revoke — `(vpn_configuration_id, vpn_generation)`; точные unique indexes уже находятся в expand-миграции `0007` и SQLAlchemy metadata.
- Node и panel repositories используют DB-authoritative `INSERT ... ON CONFLICT DO NOTHING RETURNING`: если параллельная запись выиграла с другим UUID/idempotency key, проигравший writer возвращает уже сохранённого владельца физической операции и не создаёт вторую identity.
- Lookup Node VPN task стал status-agnostic и возвращает также `SUCCEEDED/FAILED/CANCELLED`. `ProvisionVpn` повторно ставит в очередь только `PENDING`, не дублирует `IN_PROGRESS`, локально финализирует `SUCCEEDED` без удалённого replay и направляет `FAILED/CANCELLED` в cleanup.
- Конфигурация `FAILED` больше не допускает выбор другого endpoint или создание replacement: ставится durable `replacement_cleanup` через `RevokeVpn`, cleanup выполняется с прежними client UUID/inbound/endpoint, и новая конфигурация разрешается только после состояния `REVOKED`.
- Переходы `cancel_provisioning_for_revoke()` и `request_cleanup_from_failed()` теперь атомарно переводят конфигурацию в `REVOKING/REVOKED desired` с новой generation. Успешная panel-компенсация завершает этот переход в `REVOKED`, записывает audit-событие и не оставляет конфигурацию зависшей.
- Завершён `CHANGE-05`: `SyncExpiredSubscriptions` заменён на `ReconcileSubscriptions`; старое имя сохранено только как command/worker compatibility wrapper для ранее поставленных внутренних задач, а не как активный cron-путь.
- Reconciliation защищён PostgreSQL maintenance lease: atomic `INSERT ... ON CONFLICT ... WHERE lease_expires_at <= now RETURNING`, fenced renew/release по `(lease_name, owner_token)`, точный ответ `{"status":"already_running"}` конкурентному запуску и возобновление после истечения lease упавшего владельца.
- Вместо трёх неограниченных full scan запросов используется один keyset/`LIMIT` `UNION ALL` только по шести классам аномалий: истечение подписки, revoke без entitlement, cleanup `FAILED`, отсутствующая VPN, repair provisioning и repair revoke. Старые full-scan repository methods удалены.
- Размер запуска ограничен `RECONCILIATION_BATCH_SIZE × RECONCILIATION_MAX_BATCHES_PER_RUN`, lease продлевается после каждого обработанного batch. `PENDING/IN_PROGRESS` physical tasks исключены из repair-выборки и остаются под управлением собственных recovery loops; `SUCCEEDED` task с устаревшим локальным состоянием финализируется локально без нового удалённого side effect.
- `BACKGROUND_SYNC_INTERVAL_SECONDS` теперь действительно задаёт cadence reconciliation cron; значения валидируются как точно представимые ARQ cron-интервалы. Значения batch/max-batches/lease подключены из `Settings` и перечислены в `.env.example`.
- Завершён `CHANGE-06`: активный fake outbox удалён. Все lifecycle/admin facts записываются через отдельный `AuditRepository.append()` в `audit_events` внутри той же PostgreSQL UoW-транзакции, что и породившее их бизнес-изменение; `PaymentRepository` больше не содержит outbox API.
- Audit log стал действительно immutable: application repository имеет только append-операцию, а миграция `20260913_0010` добавляет PostgreSQL `BEFORE UPDATE OR DELETE` trigger с ошибкой `55000`. Индексы журнала приведены к `(aggregate_type, aggregate_id, created_at DESC)` и `(event_name, created_at DESC)`.
- Rolling compatibility сохранена: `outbox_events` пока не удаляется; `AFTER INSERT` trigger зеркалирует записи старых replica в audit log по nullable unique `legacy_outbox_event_id`, а catch-up copy запускается после установки trigger и идемпотентен через `ON CONFLICT DO NOTHING`.
- `PublishOutbox`, outbox list/mark/reschedule state machine, `JobName.PUBLISH_OUTBOX`, producers и cron удалены. Старое ARQ-имя `publish_outbox` зарегистрировано только как database-free tombstone и всегда возвращает `{"status":"deprecated_noop"}` для уже лежащих в Redis задач.
- Добавлен ADR `docs/adr/0001-transactional-audit-log.md`: прежний publisher только писал log и помечал строку доставленной, хотя broker/consumer/ack отсутствовали; поэтому системе нужен audit log, а не фиктивная модель доставки.
- Завершён `CHANGE-11`: admin API для subscriptions, VPN configurations, payment orders, nodes и node tasks принимает `limit=1..200`/`offset>=0` с backward-compatible defaults `100/0`, запрашивает у repository `limit + 1`, возвращает исходный `list[...]` и заголовки `X-Page-Limit`, `X-Page-Offset`, `X-Has-More` без `COUNT(*)`.
- Все пять paginated repository-запросов имеют стабильную сортировку с primary-key tiebreaker; admin UI использует server-side страницы по 50 записей, переходы `offset ± 50`, состояние `has_more` из response headers и явно обозначает, что показана только текущая страница.
- Реализация `CHANGE-12` доведена на уровне кода: создание tariff/server/node/endpoint использует DB-authoritative `INSERT ... ON CONFLICT DO NOTHING RETURNING`; для node и endpoint заданы точные conflict targets, а server намеренно учитывает оба независимых уникальных ключа — имя и host.
- Пустой `RETURNING` преобразуется в domain `ConflictError` и HTTP 409; проигравший node INSERT не доходит до создания credential. Ошибки дочерней записи остаются внутри общей UoW-транзакции и откатывают родителя; `CHECK`/`FOREIGN KEY` не перехватываются как conflict.
- Добавлены 10 быстрых regression-тестов SQL/API/use-case контракта и 6 настоящих PostgreSQL integration-сценариев: параллельные tariff/server/node/endpoint запросы, один credential победителя, `NULLS NOT DISTINCT`, rollback и немаскированные ограничения.
- `CHANGE-12` полностью подтверждён отдельным GitHub Actions workflow на PostgreSQL 16.14: все 6 PostgreSQL integration-сценариев прошли без skipped; production-код и семантика тестов для acceptance не менялись.
- Завершён `CHANGE-08` на уровне кода и чистой Python-установки: добавлены SHA-256 hash-pinned `requirements/runtime.lock`, `requirements/dev.lock` и `requirements/build.lock` для Python 3.12; dev-lock является точным надмножеством runtime-lock, а build-lock совпадает с `build-system.requires`.
- Runtime зафиксирован на совместимой паре FastAPI `0.136.3` и `prometheus-fastapi-instrumentator` `7.1.0`; диапазон FastAPI ограничен `<0.137.0`, потому что ветка `0.137+` вводит lazy `_IncludedRouter`, который instrumentator `7.1.0` не умеет обрабатывать.
- Dockerfile устанавливает только `build.lock` и `runtime.lock` с `--require-hashes`, затем проект с `--no-deps --no-build-isolation` и выполняет `pip check`; обновление pip и разрешение project dependency ranges во время image build удалены, digest Python 3.12 base image сохранён.
- Добавлен пользовательский чек-лист `CHANGE12_CHECKLIST_RU.md` с изолированным PostgreSQL 16 стендом, командами тестов и ручной проверкой административной панели.
- Redis оставлен disposable; Prometheus ограничен bind `127.0.0.1:9090`; добавлен отдельный Compose migrate job и schema assertion для worker/readiness.
- Завершён `CHANGE-07`: `RetireNodeJournalRecords` выбирает не более 100 terminal NodeTasks без `journal_retired_at`, закрывает первую UoW до сетевого запроса и после подтверждения Node Agent открывает отдельную транзакцию для fenced-отметки по неизменившимся `node_task_id`, terminal status и `idempotency_key`.
- Worker запускает bounded retirement job каждую минуту. Ответы `retired` и `already_retired` безопасно сходятся к одной центральной отметке; `operation_in_progress`, отсутствующее подключение к node, сетевые ошибки и неожиданные ответы не помечают запись удалённой и остаются для следующего прохода.
- HMAC-authenticated `POST /agent/idempotency/retire` удаляет только `completed/retryable`, для отсутствующей записи возвращает `already_retired`, а для `in_progress` всегда отвечает `409 operation_in_progress`, включая истёкший lease. Подписанный idempotency key обязан совпадать с body.
- Time-based retirement полностью удалён из active design: больше нет `NODE_AGENT_IDEMPOTENCY_RETENTION_DAYS`, `_journal_maintenance()` и `prune_completed()`. SQLite retirement сериализован с claim/reclaim через `BEGIN IMMEDIATE`; legacy pruning index удаляется при инициализации.
- Для реального migration acceptance добавлен отдельный GitHub Actions стенд PostgreSQL 16. Исторический `metadata_v1` исправлен так, чтобы `payment_order_id` впервые добавлялся миграцией `0006`, а не присутствовал уже в snapshot `0001`.
- После schema assertion worker выполняет один bounded startup recovery pass (до 100 записей каждого типа): received payment events, stale/due node tasks, panel provision tasks и panel revoke tasks.
- Удалён глобальный Redis service locator (`get_redis`/`set_redis`): Redis теперь принадлежит DI container; добавлены architecture guards против возврата locator и новых production imports через compatibility `infrastructure/db`.
- Завершён `CHANGE-10`: создание и повтор заказа вынесены в stateless `OrderFlow`; удалены process-local `_order_intents` и `OrderIntentContext`; после перезапуска бота callback повторно получает актуальный enabled-тариф из backend и использует прежний idempotency key `tg-ui2:{telegram_id}:{tariff_id}:{intent_id}`.
- `Settings.bot_dedup_ttl_seconds` теперь передаётся в Telegram controller и используется для всех Telegram dedup keys вместо hardcoded TTL; неположительное значение отклоняется конфигурацией.
- Полностью завершён targeted scope `CHANGE-16`. Node health boundary теперь использует frozen typed dataclasses `NodeHealthSnapshot`/`NodeCapacitySnapshot`: wire payload преобразуется в infrastructure adapter, а application health sync получает типизированные status, version и capacity вместо обхода `dict[str, Any]`. Неизвестный health status нормализуется в fail-closed `UNKNOWN`, некорректные capacity values отклоняются.
- Новые audit paths используют `AuditEventName` и `AuditAggregateType` на application/repository boundary; concrete repository сохраняет прежние строковые DB-значения. Architecture test запрещает возврат строковых литералов во все вызовы `uow.audit.append()`.
- Финальный audit подтвердил остальные решения `CHANGE-16`: node selection уже использует `NodeSelectionCandidate`, state/reconciliation paths — доменные enums, Settings validator разделён, Redis locator удалён, compatibility DB facade и `get_engine/set_engine` намеренно сохранены. Глобальный refactor persistence mappings, `AdminOperations`, refund aggregate и compatibility facade не выполнялся согласно спецификации.
- Устранены 17 унаследованных ложных падений XUI/production-settings тестов: три fixtures, которые намеренно включают XUI, теперь явно задают допустимый `node_agent_inbound_id="1"`. Production validator и runtime/business code не изменялись.
- Добавлен финальный GitHub Actions gate `.github/workflows/final-acceptance.yml`: полный pytest использует настоящие PostgreSQL 16 и Redis и запрещает любые failures/errors/skips; второй job выполняет `docker compose build --no-cache`, миграцию и smoke всего локального стека.
- Clean Docker acceptance выявил и устранил реальный deployment-дефект: установленный wheel искал Alembic относительно `site-packages`. Schema assertion теперь находит `alembic.ini` и каталог миграций как из source checkout, так и из runtime working directory контейнера; добавлен regression-тест.
- Добавлен единый пользовательский runbook `LOCAL_RUNBOOK_RU.md`: подготовка `.env`, сборка, запуск, health/schema checks, административная панель, bot, полный real-service pytest, обновление, backup и production checklist.

### Проверено

- Финальный real-service run: GitHub Actions [`35254302019`](https://github.com/Military05/ProjectVPN/actions/runs/35254302019) — `337 passed`, `0 failed`, `0 errors`, `0 skipped` на PostgreSQL 16 и Redis.
- В том же run успешно выполнены чистая `docker compose build --no-cache`, migration head `20260913_0010`, schema-aware `/health/ready`, работа API, worker, node-agent, PostgreSQL, Redis и Prometheus, admin UI/API/pagination smoke и bot composition без обращения к внешнему Telegram API.
- После исправления runtime Alembic path локальный набор без внешних сервисов: `329 passed, 8 skipped`; все восемь skips затем включены и успешно пройдены в real-service run.
- Целевой набор `CHANGE-03`: `52 passed, 1 skipped`. Проверены fail-closed availability, формула effective capacity, deterministic weighted tickets, ONLINE-before-DEGRADED, endpoint deduplication, двухstatementный `FOR UPDATE` contract, post-lock revalidation без side effects и dispatch preflight для provision/revoke. Единственный skip — новый concurrent final-slot test без локального PostgreSQL.
- Настоящий concurrent final-slot test на PostgreSQL 16: GitHub Actions [`35031255654`](https://github.com/Military05/ProjectVPN/actions/runs/35031255654) — `1 passed`. Оба provisioner получили один и тот же pre-lock snapshot свободного последнего slot; после сериализации по node-row lock итогом стали один `queued`, один `waiting_for_node_capacity` и ровно по одной configuration, NodeTask и audit-записи.
- Контрольный полный прогон после `CHANGE-03` с production-valid `NODE_AGENT_INBOUND_ID=1`: `323 passed, 8 skipped`. По сравнению с предыдущим baseline добавлены 23 успешных сценария; новый восьмой skip — только real-PostgreSQL final-slot test.
- Сырой полный прогон после `CHANGE-03`: `306 passed, 17 failed, 8 skipped`. Перечень 17 унаследованных XUI/production-settings failures не изменился; новых падений нет.
- Целевой набор `CHANGE-16`: `18 passed`. Проверены typed/frozen DTO и wire conversion, fail-closed unknown status, capacity validation, health-sync consumption, enum-only audit boundary, строковая DB-совместимость, Redis locator guard и запрет production imports через compatibility DB facade.
- Контрольный полный прогон после `CHANGE-16` с `NODE_AGENT_INBOUND_ID=1`: `328 passed, 8 skipped`. До актуализации fixtures сырой прогон составлял `311 passed, 17 failed, 8 skipped`.
- После актуализации трёх XUI fixtures целевой набор даёт `34 passed`, а полный `pytest -q` без env override — `328 passed, 8 skipped`. Все runnable локальные тесты проходят; production validator по-прежнему отклоняет строковый XUI inbound.
- `python -m compileall -q src tests alembic` — успешно.
- Целевой набор `CHANGE-07`: `23 passed, 1 skipped` локально. Проверены bounded/two-phase use case, conditional fencing, client/route HMAC contract, все состояния Node Agent journal, retirement/claim race, отсутствие TTL-механизма и регистрация cron; единственный skip — отдельный real-PostgreSQL тест без локального сервера.
- Настоящий rolling migration smoke на PostgreSQL `16.14`: GitHub Actions [`34984436733`](https://github.com/Military05/ProjectVPN/actions/runs/34984436733) — `1 passed`. На чистой БД выполнена вся цепочка до `0009`, затем `0009 → 0010`; подтверждены catch-up старых outbox-строк, mirror INSERT от старой replica, сохранение `outbox_events`, оба DESC-индекса, запрет UPDATE/DELETE с SQLSTATE `55000` и повторный `upgrade head` без потери данных.
- Целевой набор `CHANGE-06`: `115 passed` — append-only repository, transactional rollback audit-факта, audit wiring всех затронутых use cases, отсутствие активной outbox state machine, rolling mirror/catch-up/immutability migration contract и database-free Redis tombstone.
- Целевой набор `CHANGE-05`: `51 passed` — maintenance lease/owner fencing, точный concurrent result, bounded keyset batches, шесть anomaly actions, enqueue failure, lease loss, отсутствие full-scan cron, compatibility wrapper, repository SQL contract и локальное завершение `SUCCEEDED` Node/panel task без replay.
- Целевой набор `CHANGE-04`: `70 passed` — domain transitions, Node/panel task states, terminal local recovery, cleanup-before-replacement, original endpoint/client preservation, physical-index/repository conflict contracts, same-key central retry и Node Agent ambiguous-operation recovery.
- Целевые regression-тесты `CHANGE-12`: `10 passed`; совместно с тестами `CHANGE-11`: `28 passed`.
- Настоящий PostgreSQL-набор `CHANGE-12`: GitHub Actions [`35252712448`](https://github.com/Military05/ProjectVPN/actions/runs/35252712448) на PostgreSQL `16.14` — `6 passed in 0.93s`, без `skipped`.
- Целевые regression-тесты `CHANGE-11`: `18 passed` (HTTP defaults/bounds/body, API query contract, probe row/headers, application forwarding, repository window/stable ordering и UI contract).
- Regression-тесты `CHANGE-08`: `5 passed` (точные pins/hashes всех lock-файлов, runtime ⊂ dev, build metadata, Dockerfile contract и живой FastAPI/Prometheus HTTP smoke).
- `node --check` для admin UI JavaScript — успешно; `pip check` — зависимости согласованы.
- Чистая установка `build.lock` + `runtime.lock` с `--require-hashes`, установка проекта без dependency resolution и `pip check` — успешно; `GET /health/live` вернул `200`, `_IncludedRouter` в маршрутах отсутствует.
- Чистая установка `dev.lock` с `--require-hashes` и целевой pytest-набор — успешно.
- Полный `pytest -q` после `CHANGE-04`: `222 passed, 30 failed, 6 skipped`. От baseline `198 passed, 34 failed, 6 skipped` добавлено 20 новых успешных CHANGE-04 сценариев и восстановлены четыре относящиеся к operation identity проверки; новых падений нет, оставшиеся 30 унаследованы.
- Полный `pytest -q` после `CHANGE-05`: `251 passed, 30 failed, 6 skipped`. Добавлено 29 успешных CHANGE-05 сценариев; перечень 30 унаследованных падений не изменился, новых падений нет.
- Полный `pytest -q` после `CHANGE-06`: `268 passed, 19 failed, 6 skipped`. Добавлено 6 новых проверок и восстановлено 11 старых тестов, чьи fake repositories/metadata expectations всё ещё описывали прежний outbox; новых падений нет. Оставшиеся 19 унаследованных падений относятся к route snapshots и XUI/production-settings contract, а не к `CHANGE-06`.
- Полный `pytest -q` после `CHANGE-07`: `283 passed, 17 failed, 7 skipped`. Новых падений нет; два старых route-snapshot падения устранены актуализацией Node Agent contract. Оставшиеся 17 относятся к прежним XUI/production-settings тестовым fixtures, которые включают XUI с дефолтным строковым inbound `main-vless`, а не к journal retirement.
- Контрольный полный прогон с production-valid `NODE_AGENT_INBOUND_ID=1`: `300 passed, 7 skipped`. Семь skips — шесть PostgreSQL-сценариев `CHANGE-12` и локальный дубль real-PostgreSQL проверки `0010`; последняя отдельно успешно выполнена в GitHub Actions.
- `pip check`, `git diff --check`, `alembic heads` (`20260913_0010`), `compileall`, YAML parse workflow и `node --check` после `CHANGE-07` — успешно.
- `docker-compose.yml` разбирается YAML-парсером; `migrate`, healthcheck API и локальный bind Prometheus подтверждены реальным запуском, а не только статической проверкой.

## Что дальше

1. Для обновления используйте раздел 10 в [LOCAL_RUNBOOK_RU.md](LOCAL_RUNBOOK_RU.md).
   Сначала сделайте резервную копию. Дождитесь завершения `migrate`, проверьте
   `20261212_0014` для SUB-06, `/health/ready` и время последнего опроса в админке.
2. Перед выкладкой проверьте оба задания GitHub Actions на нужном коммите.
3. На отдельном стенде с вашими настройками Telegram, платежей и XUI проведите
   полный сценарий покупки, выдачи и отзыва VPN. Настройте домен, HTTPS,
   резервное копирование и мониторинг по разделу подготовки production в инструкции.
