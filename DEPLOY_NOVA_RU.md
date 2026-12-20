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

1. Создать пользователя с принадлежащим вам тестовым email и проект с системным
   ключом **`nova-test`**. В новом проекте оставить один активный маршрут.
2. Открыть «Провайдеры и подключения» → «Универсальное JSON API» → **«Заполнить Nova / Lava»**.
3. Вставить Bearer token магазина в Auth token. Secret key и заголовки подписи
   провайдера оставить пустыми. Создать и подключить к `nova-test`.
4. Оставить включённым извлечение QR со страницы оплаты. Для Nova используются
   `https://24nova-ai.ru`, POST `/api/v1/external/payments`, GET
   `/api/v1/external/payments/{transaction_id}` и тело с `transaction_id`, `email`, `amount_rub`.
5. В реквизитах интеграции партнёра создать и сохранить **два других ключа**:
   Auth token и Secret key. Они потребуются локальному тестовому клиенту.
6. Callback URL на первый тест получения QR можно оставить пустым. Для полного
   теста итогового статуса позже указывается принадлежащий партнёру HTTPS endpoint.

Пул email общий на панель. При неизвестном email Nova может создать учётную запись.
Ключи самого Lava в панель вводить не нужно: магазин уже использует их на своей стороне.

## 5. Сымитировать запрос партнёра и увидеть время

На Mac:

```bash
cd /Users/dshpeka/Desktop/PythonProjects/pannel_qr
python3 scripts/test_partner_payment.py \
  --url 'https://panel.24nova-ai.ru/api/v1/external/nova-test/payments' \
  --amount-rub 100 \
  --description 'Тест Nova Lava — время QR' \
  --create-only
```

Скрипт скрыто спросит **два ключа партнёра из проекта панели**, сформирует UUID,
подпишет запрос и создаст настоящий неоплаченный счёт на 100 ₽. Деньги автоматически
не списываются: QR не открывается и оплата не подтверждается.

Пример формы вывода, значения времени здесь условные:

```text
Transaction UUID: ...
Status: pending
Amount: 100 RUB
Partner HTTP create time: 6.500 s
Panel QR acquisition time: 6.131 s
Payment URL: https://qr.nspk.ru/...
QR URL: https://qr.nspk.ru/...
```

Первое время включает сеть между Mac и панелью и весь HTTP-ответ. Второе хранится
в БД панели: от входа запроса в приложение до получения прямого QR.

В журнале панели найти UUID из вывода. В строке платежа и маршруте будет тот же
замер `QR: … с`. Поле `qr_acquisition_ms` также возвращается через API статуса.
Для повторного измерения новой заявки запускать команду заново с новым UUID;
после таймаута повторять с выведенным `--transaction-id`, чтобы не создать другой счёт.
Идемпотентный повтор вернёт первоначальный замер, а не новый.

Если получен `failed`, отсутствие ссылки, 502/503 или таймаут — открыть маршрут
платежа и прислать ошибку без токенов. Проверить worker, доступ сервера к Lava,
Chromium/Xvfb и статус маршрута: после неудачи действует cooldown.

Порядок объединения Compose и import Caddy сверены с
[Docker Compose](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) и
[документацией Caddy](https://caddyserver.com/docs/caddyfile/directives/import).
