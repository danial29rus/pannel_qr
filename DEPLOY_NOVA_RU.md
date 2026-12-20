# Панель panel.24nova-ai.ru рядом с Nova

Источник магазина проверен в `/Users/dshpeka/Desktop/PythonProjects/novacontent-ai`.
В нём уже работают Caddy, API `/api/v1/external/payments` с Bearer token и Lava.
Далее предполагается, что этот магазин установлен на сервере в `/opt/nova`.
Новая панель устанавливается в `/opt/panel-nova` отдельным Compose-проектом и с новой БД.

## 1. DNS и перенос текущего кода

Создать A-запись `panel.24nova-ai.ru` на IP сервера Nova. Если есть AAAA-запись,
она тоже должна вести на этот сервер. Входящие 80/443 уже обслуживает Caddy магазина.

На Mac, в каталоге этой панели, заменить `IP_СЕРВЕРА_NOVA` настоящим IP:

```bash
cd /Users/dshpeka/Desktop/PythonProjects/pannel_qr
ssh root@IP_СЕРВЕРА_NOVA 'mkdir -p /opt/panel-nova'
rsync -av \
  --exclude='.git/' --exclude='.venv/' --exclude='.env' --exclude='.env.production' \
  --exclude='.secrets/' --exclude='__pycache__/' --exclude='.pytest_cache/' \
  --exclude='frontend/node_modules/' --exclude='frontend/dist/' --exclude='*.egg-info/' \
  ./ root@IP_СЕРВЕРА_NOVA:/opt/panel-nova/
ssh root@IP_СЕРВЕРА_NOVA
```

Это переносит и текущие незакоммиченные изменения. Обычный `git pull` их не получит.

## 2. Установить отдельную панель

На сервере нужен Docker Compose plugin, Python 3 и OpenSSL. Если Nova уже работает,
Docker установлен. Вместо `ВАШ_EMAIL` указать действующий контакт для сертификата.

```bash
cd /opt/panel-nova
python3 scripts/configure_nova_panel.py --acme-email ВАШ_EMAIL
docker network inspect nova_panel_proxy >/dev/null 2>&1 || docker network create nova_panel_proxy
bash scripts/install-production.sh
```

Первый скрипт создаёт `.env.production` с новыми секретами и правами 600, не печатая
их. При существующем файле отказывается его перезаписывать. Значения для этой установки:

```env
COMPOSE_PROJECT_NAME=panel-nova
COMPOSE_PROFILES=processing
PANEL_DOMAIN=panel.24nova-ai.ru
DEPLOY_MODE=caddy-shared
PROXY_NETWORK=nova_panel_proxy
PANEL_API_ALIAS=panel-nova-api
PANEL_FRONTEND_ALIAS=panel-nova-frontend
API_BIND_PORT=18280
PANEL_BIND_PORT=15274
LAVA_BROWSER_HEADED=true
```

Установщик отдельно спросит пароль Basic Auth (логин `panel`) и основной пароль
панели (логин `admin`). Использовать разные пароли. Он собирает образы, применяет
миграцию `0012_qr_timing_login_limits` и запускает API, frontend и worker.

Проверка:

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml ps
curl -fsS http://127.0.0.1:18280/ready
docker compose --env-file .env.production -f docker-compose.prod.yml logs --tail=80 api worker
```

Ожидается `{"status":"ready"}`. Здесь надо подтвердить работу API-образа: локальная
проверка его полной сборки ранее остановилась на получении `setuptools` внутри Docker.
При ошибке не переходить к следующему шагу; сохранить текст ошибки сборки.

Если первая сборка уже сорвалась, но установщик создал `.env.production` и файл
Basic Auth, после получения исправления продолжить без повторной генерации паролей:

```bash
cd /opt/panel-nova
git pull --ff-only
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
curl -fsS http://127.0.0.1:18280/ready
```

Ошибка `libatomic.so.1` при запуске Playwright исправлена установкой `libatomic1`
и `libstdc++6` до запуска его Node-драйвера.

Если API находится в `Up (unhealthy)`, лог пустой, а `docker top` показывает только
`xvfb-run` и Xvfb, обёртка может зависнуть на сигнале готовности, работая как PID 1.
В Compose для API включён `init: true`. После получения этой правки достаточно
пересоздать API на уже собранном образе:

```bash
cd /opt/panel-nova
git pull --ff-only
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --no-deps --force-recreate api
curl --retry 15 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:18280/ready
```

## 3. Подключить домен к Caddy Nova

```bash
cd /opt/panel-nova
bash scripts/enable_nova_proxy.sh /opt/nova
```

Скрипт сохраняет копию Caddyfile, добавляет import нового сайта, создаёт в Nova
`docker-compose.override.yml`, проверяет конфигурацию и пересоздаёт только Caddy.
Это краткий перезапуск общего входного прокси. Другие контейнеры магазина не
пересобираются. Если override-файл уже существует, скрипт остановится до изменений:
в него надо вручную объединить содержимое `deploy/nova/docker-compose.panel.yml`.

Default override автоматически применяется обычными `docker compose` командами,
включая `scripts/update.sh` Nova. Сеть и upstream-имена отдельные; новая панель не
использует алиасы `panel-api`/`panel-frontend` других установок.
Import добавляется в Caddyfile магазина локально. Если последующий `git pull`
обновляет этот же файл и сообщает конфликт, сохранить строку import при объединении;
автоматического разрешения таких конфликтов скрипт не выполняет.

Проверить с Mac или сервера:

```bash
curl -I https://panel.24nova-ai.ru/
curl -fsS https://panel.24nova-ai.ru/ready
```

Для `/` без Basic Auth ожидается **401**, для `/ready` — JSON `ready`.
Открыть `https://panel.24nova-ai.ru`, пройти Basic Auth (`panel`), затем вход панели (`admin`).

## 4. Соединить панель с магазином

В магазине создать **отдельный** Bearer token для панели. Его принимает настройка
Nova `PAYMENTS_API_TOKENS` — JSON-массив строк. Новый токен добавить к существующим,
не заменяя их. Не путать его с ключами партнёра, Basic Auth и ключами Lava.

Для генерации нового токена на сервере:

```bash
openssl rand -hex 32
```

В `/opt/nova/.env` должно быть `PAYMENT_PROVIDER=lava`, действующие `LAVA_SHOP_ID`
и `LAVA_SECRET_KEY`, а `PAYMENTS_API_TOKENS` должен содержать новый токен. После
редактирования применить только конфигурацию API/worker магазина:

```bash
cd /opt/nova
docker compose up -d api worker
```

В панели:

1. В «Проекты» создать проект **Nova Test**, системный ключ **`nova-test`**. Указать
   компанию, имя владельца и принадлежащий вам тестовый email. Владелец создаётся
   автоматически и попадает в общий пул email. В проекте оставить один активный маршрут.
2. Открыть «Провайдеры и подключения» → «Универсальное JSON API» → **«Заполнить Nova / Lava»**.
3. Вставить Bearer token магазина в Auth token. Secret key и заголовки подписи
   провайдера оставить пустыми. Создать и подключить к `nova-test`.
4. Оставить включённым извлечение QR со страницы оплаты. Для Nova используются
   `https://24nova-ai.ru`, POST `/api/v1/external/payments`, GET
   `/api/v1/external/payments/{transaction_id}` и тело с `transaction_id`, `email`, `amount_rub`.
5. В реквизитах интеграции партнёра создать и сохранить **два других ключа**:
   Auth token и Secret key. Для единого `/transactions/qr` нужен только Auth token;
   Secret key используется альтернативным API с подписью.
6. Callback URL на первый тест получения QR можно оставить пустым. Для полного
   теста итогового статуса позже указывается принадлежащий партнёру HTTPS endpoint.

Пул email общий на панель. При неизвестном email Nova может создать учётную запись.
Ключи самого Lava в панель вводить не нужно: магазин уже использует их на своей стороне.

## 5. Проверить через единый endpoint QR

Для всех проектов адрес одинаковый:

```text
POST https://panel.24nova-ai.ru/api/v1/transactions/qr
Authorization: Bearer <Auth token выбранного проекта панели>
```

Проект определяется по токену. Здесь используются `amount`, `currency` и
`merchant_transaction_id`. Не требуется передавать ID проекта, email покупателя,
токен магазина или HMAC Secret key.

На Mac:

```bash
cd /Users/dshpeka/Desktop/PythonProjects/pannel_qr
python3 scripts/test_merchant_qr.py --amount-rub 100
```

Скрипт скрыто спросит **Auth token проекта панели**, сформирует UUID и создаст
настоящий неоплаченный счёт на 100 ₽. Деньги автоматически не списываются: QR
не открывается и оплата не подтверждается. Вывод содержит ID панели, UUID заявки,
ссылку СБП и два замера: `Partner HTTP create time` и `Panel QR acquisition time`.
Второй замер также возвращается полем `qr_acquisition_ms` в API-ответе.

Первое время включает сеть между Mac и панелью и весь HTTP-ответ. Второе хранится
в БД панели: от входа запроса в приложение до получения прямого QR.
В журнале панели найти выведенный ID или UUID — в строке и маршруте будет тот же замер.

Для новой заявки запускать команду заново с новым UUID. После таймаута повторять
с тем же ID, чтобы получить результат той же операции:

```bash
python3 scripts/test_merchant_qr.py --amount-rub 100 --merchant-transaction-id ВЫВЕДЕННЫЙ_UUID
```

Идемпотентный повтор вернёт первоначальный замер, а не новый. Если получен 502/503
или таймаут — открыть маршрут платежа и прислать ошибку без токенов. Проверить
worker, доступ сервера к Lava, Chromium/Xvfb и статус маршрута: после неудачи действует cooldown.

Альтернативный API с `X-Platform-*` и подписью остаётся доступен по адресу
`/api/v1/external/nova-test/payments`; его проверяет `scripts/test_partner_payment.py`.
Это отдельный контракт с полями `transaction_id` и `amount_rub`.

## 6. Проверить скорость получения QR

Получение уже созданного платежа с тем же UUID не является замером создания:
HTTP-запрос может занять 80 мс, а `qr_acquisition_ms` останется первоначальным.
Для сравнения запускать `scripts/test_merchant_qr.py --amount-rub 100` без фиксированного
`--merchant-transaction-id`: каждый запуск создаёт новую заявку.

Добавлены кэш публичных версионированных JS/CSS Lava и детализация `qr_timings_ms`.
Перехват запросов Playwright отключает его штатный HTTP-кэш, поэтому без отдельного
кэша эти файлы загружались заново в каждом контексте. Кэш ограничен 16 MiB / 128 файлов,
учитывает запреты кэширования и TTL. HTML, API, cookies и QR-ссылки не кэшируются;
контексты покупателей остаются изолированными.

CLI показывает время API магазина (`provider_api_ms`), извлечения QR (`qr_extraction_ms`),
старта/очереди браузера и отдельных запросов страницы Lava. Детализация сохраняется
в `transactions.extra`, поэтому polling не перезаписывает её. Для повторов провайдера
`provider_total_ms` включает все попытки; вложенные этапы относятся к последней
успешной попытке и не складываются с общим временем.

После перезапуска API первый счёт наполняет кэш, следующие новые счета используют
те же публичные файлы. Сравнить хотя бы две-три новые заявки. Насколько сократится
задержка именно на сервере, определяется этими замерами; время ответа самой Lava
кэш файлов не сокращает.

Обновление на уже работающем сервере:

```bash
cd /opt/panel-nova
git pull --ff-only
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build --no-deps api
```

Новых миграций БД и изменений ключей для этой оптимизации не требуется.

### Ранний возврат из step-one

Если `step-one` уже вернул `data.url` с прямой NSPK-ссылкой, готовый результат
используется сразу. `status: 202` и `status_check: false` внутри JSON сами по себе
не означают отсутствие QR. HTTP-код проверяется отдельно: допускаются ответы 2xx
с валидной ссылкой. JSON читается и при `Content-Type: text/html`, как в ответе PHP Lava.

Навигация ждёт только начала загрузки документа (`commit`), а не DOMContentLoaded:
готовый QR не удерживается до окончания загрузки CSS/модулей. В ответе API и CLI
поле `qr_source` показывает `lava.step-one`, `lava.step-two`, `lava.websocket` или `lava.dom`.
Метрика `qr_ready_ms` показывает момент первого получения ссылки относительно
старта извлечения. `checkout_navigation_ms` теперь означает время до commit;
для сравнения версий ориентироваться на общее время, а не только на этот вложенный этап.
Таймауты не менялись.

Форма также может прислать QR через `wss://ws.lava.ru/invoice`:
событие `update_payment_data`, ссылка в `data.url`. Обработчик слушает входящие
кадры соединения самой формы до начала навигации и возвращает ссылку сразу,
проверяя совпадение `invoice_id` и точный домен `qr.nspk.ru`.
Ожидать появления ссылки в DOM или обновлять страницу не требуется.
Это сокращает только задержку извлечения после получения события; время
подготовки QR провайдером определяется новым замером на свежем заказе.
Playwright пока остаётся для запуска штатного процесса формы.

Чтение кадров использует событие
[`framereceived` Playwright](https://playwright.dev/python/docs/api/class-websocket#web-socket-event-frame-received).

При ошибке извлечения API пишет `Lava QR extraction failed` с причиной
`timeout` или `browser_error`, длительностью и диагностикой: этапами загрузки,
HTTP-кодами формы, счётчиками сообщений WebSocket и ошибок страницы/сети.
Для успешных HTTP-ответов отдельно сохраняются числовой статус из JSON,
признак ошибки и известные флаги процесса (`fingerprint`, `is_redirect`,
`is_need_get_info`): HTTP 200 сам по себе не подтверждает создание QR.
Содержимое сообщений, URL заказов, токены и тексты исключений не логируются.
Эти данные нужны для определения причины 502; сам по себе 502 её не указывает.

Если JSON формы содержит `status: 403`, непустое поле `error` и не содержит
прямого QR, это явный отказ подготовки платежа. Извлечение прекращается сразу
с `reason=provider_rejected`; JSON API адаптер не повторяет такой отказ трижды.
В трассе заказа сохраняется `Lava rejected payment preparation (API status 403)`.
Обычное ожидание QR и таймауты не меняются. Точная причина отказа определяется
по полю `error` у Lava или через поддержку провайдера; HTTP 200 не отменяет отказ.

Порядок объединения Compose и import Caddy сверены с
[Docker Compose](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) и
[документацией Caddy](https://caddyserver.com/docs/caddyfile/directives/import).
