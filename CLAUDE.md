# Поставки Ozon — памятка для Claude

Программа создаёт FBO-поставки (кросс-докинг) в Озоне партиями: распределение товаров по кластерам →
заявки → грузоместа → этикетки → пропуск. Один код — и Windows `.exe`, и сервер в Docker.
Пользователь пишет по-русски; отвечать по-русски, коротко, без лишних терминов.

## Как работаем
- Перед большой фичей — коротко изложить, как понял, и предложить варианты; мелкие правки — сразу.
- Каждое изменение заканчивается выпуском версии (пользователь так просит: «создай PR и выкати»):
  1. `version.py`: поднять `VERSION` (x.y.Z — исправление, x.Y.0 — новое), `RELEASE_DATE`, запись в начало `CHANGES`;
  2. та же запись в начало `CHANGELOG.md`;
  3. PR в `main` и merge. GitHub сам: `release.yml` — `.exe` и выпуск vX.Y.Z (по изменению `version.py`),
     `docker.yml` — образ `ghcr.io/digushok/postavka:latest` и `:X.Y.Z`. Готовность образа можно ждать по
     манифесту ghcr (`/v2/digushok/postavka/manifests/X.Y.Z` → 200).
  4. Пользователю сказать: OMV → Compose → Files → `postavka` → **Pull**, затем **Up**.
- Перед выпуском: `python -m pytest -q tests` и `python tools/scenarios/run_all.py` (демо-Озон, все сценарии).
  В сборке GitHub нет pytest: `python -m unittest discover -s tests` — новые тесты писать на unittest, `import pytest` нельзя.
- Параллельные задачи (несколько чатов в одном репозитории): номер версии брать только прямо перед PR —
  `git fetch origin main`, rebase на свежий main, следующий свободный номер; в `version.py` и `CHANGELOG.md` сохранить
  записи обеих задач (своя — сверху). Перед merge ещё раз `git fetch`: main сдвинулся — снова rebase, перенумеровать
  версию, прогнать тесты, обновить ветку PR.
- GitHub: MCP-инструменты GitHub могут быть недоступны — тогда `gh api` (REST) для PR и merge.

## Код
- `app.py` — HTTP-сервер (stdlib), все `/api/...` (таблица `ROUTES`), режим сервера `OZON_SUPPLIES_SERVER=1`.
  Магазин запроса — заголовок `X-Shop` вкладки (`APP.shop` в app.js; у ссылок `?shop=`, `shopQ()`), иначе cookie (3.16.1):
  в двух вкладках могут быть разные магазины. После выбора/создания магазина в JS выставлять `APP.shop`.
- `worker.py` — создание партии в потоке (`Run`): черновики → заявки → конвейер грузомест/этикеток (`_pipe_step`).
  Очереди действий во время работы: `REPLACE`, `ADD` (поставка по номеру), `MERGE` (объединить кластеры),
  `RELAYOUT` (свои коробки и состав: «Изменить» — добавить/убрать товар, `_new_products` в app.py), `NEWSUP` («+ Новая поставка»,
  `add_new_supply`, `want_noslot`) — разбираются в `take_replacements`.
  «Заменить или убрать товар» во всей партии (6.13.0): очередь `SWAP`, `take_swaps` → `run_swap` → `swap_one` (new None — убрать);
  ход — `b.swap` (после остановки доделывает «Продолжить»), итог — `b.swap_results`; отказ Озона — поставка не меняется,
  `recreate` — отменить заявку и создать новую; `/api/batch/swap`, `askSwap` в app.js; сценарий `swap_product`. На настоящем Озоне не проверено.
  Нетронутые грузоместа остаются (6.14.0, и в `relayout`): `renew_cargo` — коробки с прежним ключом (`keep_boxes`), лишние удаляет
  `cargo_step` (`cargo_drop`, `/v1/cargoes/delete` — до 70, нельзя удалить все); не вышло — `cargo_retry` → `cargo_anew` (все заново,
  `reprint_all`). На настоящем Озоне не проверено. Описание API Озона — `docs/api_specs` в репозитории ozon_data.
  Без таймслота — фоновая `start_slot_watch` (раз в минуту `slot_watch_tick`, по поставке раз в `SLOT_CHECK_EVERY` = 10 мин
  `pull_slots`: таймслот из `/v3/supply-order/get` → `orders[].timeslot.timeslot`, 3.4.0).
  «Заполнить таймслоты» (3.11.0): `fill_options` (`/v2/supply-order/timeslot/list` каждой заявки без слота), `start_fill_slots` →
  `_fill_job` в фоне (`FILLING`, `plan_fill`: auto — `choose_for_city`, pick — выбранный/`nearest_to`; `/v1/supply-order/timeslot/update`
  + `/status`), итог — `s.slot`/`s.slot_fill_error`, `b.slot_fill`; `/api/batch/slots_options`, `/api/batch/slots_fill`, `askFillSlots`.
  Сценарий — `tools/scenarios/fill_slots.py`. Методы на настоящем Озоне не проверены. Состояние партии — `batch.json`, сохраняется после каждого шага.
- `planner.py` — распределение по долям, коробки (`build_boxes`, раскладка `parse_layout` «10×24+14+10»). Кратность товара — `unit_of` (6.12.0): `multiple` true — целыми коробками, число — кратно ему (в JS `unitOf`, `multFrom`).
- `labels.py` — файлы этикеток, «По товарам» (штрихкоды, «Грузоместа» с «N шт», `_cargo_row`/`_stamp_qty`), проверка.
- Название партии (5.4.0) — `planner.auto_title` «категория + дата» (`batch_category`, `item_category`; при создании `auto_title` в партии), вручную — `title.json` (`renamed`), показ — `app.batch_name`/`name`. Записи новых карточек без поставки — строки списка (`ncRows`/`ncRow`), созданная — обычная партия.
- `storage.py` — данные: магазины, партии, отметки «Готово» (`labels_done.json`), этикетки товаров.
- `demand.py` — кнопка «По спросу»: распределение по заказам/остаткам из базы `ozon_data` (SQLite, только чтение,
  `/ozon_data/ozon.db`; репозиторий digushok/ozon_data, таблицы `hist_posting(_item)`, `snap_stock_cluster`).
  Правила — `DEFAULT_RULES`, у магазина `calc_rules` + журнал `calc_rules_log`. Тестовая база — `tests/ozon_data_fixture.py`.
  Коробки закупки («Закуплено» = 3×24+42+9×16) раздаются целиком (`assign_boxes`).
  «Закуплено» пусто — купить на N дней (`need_for_days`, `products[].days`, окно `.dm-days`/`.dm-qty`, `D.dm_qty` — посчитанное),
  кратность закупки товара — `buy_step` (Настройки → Товары), `DM.buy_step` (и в «Новой партии»).
  С 2.18.0: цена для покупателя (`load_prices`: медиана `customer_price` по заказам дня, иначе mart_daily_sku;
  `price_weights` — вне ±`price_band_pct`% вес `price_off_weight`, не для карт/флешек `is_batch_kind`),
  новый товар (6.11.3): `real_start` — без дней с ценой-заглушкой до старта, короткая история — `SHORT_BAND_K`, `load_seller_prices`; распродажи
  `sale_calendar` с весом `sale_day_weight` (`sale_days`), начало продаж (`before`), кластер с < 7 полными днями —
  × оценка/`low_own_uplift` (`few`), свой `returns_factor` у товара (`.sp-ret`). Тесты — REG1 в `tests/test_demand.py`.
  Подсказка в поле SKU шага 1 — `/api/demand/top` (`NB.top_skus`: продажи за 30 дн. без `kind_of` card/flash), `skuPopShow`.
- `newbatch.py` — кнопка «Новая партия»: образцы — группы `sku_groups` ozon_data (одна группа = одна партия);
  старт = первый день, когда цена продавца ниже цены первой продажи на `promo_drop_pct`% (или `launch_dates`);
  кривая партии = реальные продажи образцов по дням от старта (пропуски — `fill_gaps`, индексы дней не сдвигаются),
  размер = сумма средней кривой за `target_days` / `sell_through` (не пик с плато — завышало вдвое);
  образец распродан (`soldout_day`: остаток < 20% наибольшего или продано > 80% партии) — дальше пропуск,
  досчёт уровень × `soldout_decay` в день (`refs[].filled`); короткое окно долей — вес × дней/`share_min_days`,
  с пометкой о цене ещё × 0,5 (без короткого окна — × 0,75); `sale_calendar` (11.11, «Чёрная пятница») — в `excluded`;
  `next_batch` — следующая партия того же товара в днях образца режет окно и кривую;
  ручные события журнала ozon_data (`events`, `journal_events`/`events_for`) — по магазину пропуск дня, по группе — с его
  времени до конца образца; доли объёмов (объём — «64 ГБ» из названия) — `shares_window` (2.13.0, правила 1–6 в docs):
  объём — единый ключ ёмкости `vol_gb` («1024 ГБ 1 ТБ» = «1 ТБ», `variant` даёт одну подпись), окно долей — `refs[].window`; перевёрнутые цены режут объём, своя цена ±10% — только пометка, распродажа ≥ 30% после старта — объём, у половины —
  конец окна; календарь с `affects` both/volume/shares и временем «ГГГГ-ММ-ДД ЧЧ:ММ»; «кончился» — снимок, без снимка — доля
  < 15% обычной 2 дня; < 4 дней или < 100 заказов — «ненадёжно» (вес × 0,5); журнал исключений — `refs[].log`, доли по дням —
  `refs[].daily` (дни от д0); фикстуры реальных образцов — `tests/real_batches.py`;
  `price_check` — цены новых карточек (или вписанные «Цена на старте», `products[].price`) против образцов, вес в долях по разницам
  соседних цен (`share_gap_rub`); образцы для долей и для размера — `share_refs`/`size_refs`; refs пусто — `auto_refs` (вид товара `kind_of`, 4+ объёма,
  `auto_ref_days`, слабая партия по пику — только в доли), `days` — «На сколько дней партия»; ручной выбор образцов (4.8.0) — «Выбрать образцы» (`nbPickHtml`, все группы `/api/demand/groups`, `D.nb_manual`), автоподбор пуст — `nbPickDialog` вместо ошибки; черновик без карточек — `nbNewDraft`,
  «Привязать SKU» — `/api/demand/bind` (`bind_group`), «Пересчитать на сегодня» — `nbRun(true)` со столбцом «В черновике». Все правила расчёта — `docs/Правила_расчёта_Поставки.md`;
  пустое «Закуплено» считается, указанное не меняется; цена новой партии = как у образцов.
  Две марки одного объёма в партии (SRD: REMAX + BOROFONE, 4.4.0): цена объёма — по SKU основной марки (`ref_skus`,
  марка — `line_of`), доля объёма делится между товарами по продажам марок в образцах (`within_split`).
  Без карточек: шаг 1 пуст или только «Коротко» → товары с временным SKU `~64 ГБ` (`isTmp`), настоящий SKU
  вписывают потом (ключи в `D.rows[].fixed/layout` переименовываются); создать поставки с `~` нельзя.
  «Найти SKU» — `api_find_new` (последние карточки `/v3/product/list` + `/v3/product/info/list`, по объёму и дню создания).
- Остатки и поступления в «По спросу» (3.8.0): `plan_sku` считает запас по дням (`stock_at`, приход дня — до продаж,
  не ниже 0); свои заявки с датой — `load_inflows` (через `planning.supply_data`, mart_supply_eta), не сверх «в пути» снимка;
  остальное — допущение `undated_transit` now/never (`plan(undated=…)`, окно `.dm-way`, `alt` — количество при другом);
  поздние приходы — `need_one`/`fill_level(later)`. Нет снимка SKU — `stock_state` none/stale → «остаток неизвестен»
  (`stock_known`), `load_sku(asof=)`. Возвраты — `returns_share`: товар → `returns_by_kind` (`returns_kind`, birshop —
  `SHOP_RETURNS`) → `returns_factor`. Тесты — `tests/test_demand_stock.py`.
- Рекомендованное количество в шаге 1 (3.1.0): `demand.recommend` = «По спросу» на N дней, N — `rec_days_by_cat` по категории
  (`dim_product`+`dim_category.type_name`, иначе `category_of` по названию) или `rec_days`; `/api/demand/recommend`, `recHtml`/`loadRecs`. С 3.13.0 рекомендация товара в продаже (`sold` от `plan_sku`) действует сама: `applyRecs` ставит `p.qty`, `p.auto` (поле пустое, число серым), своё число — `ownQty`/`p.own`; `autoDist` — «По спросу» под «Закуплено» без окна (`applyDemand(…, quiet)`), только когда все товары шага 1 в продаже.
  «Новая партия» — последние карточки вида: `/api/products/latest_kind` (`latest_kind_cards`, без Озона — `db_recent_cards`), `ndLatest`.
- «Создать карточки и поставку» (4.2.0): `newcards.py`. Форма с временными SKU `~64 ГБ` → `/api/newcards/start` (карточки
  прошлой партии вида — `latest_kind_cards`) → «Характеристики Ozon» `/api/ext/newbatch` (`chars_url`: `OZON_CHARS_URL`, на
  сервере `http://characteristics:8775` — общая сеть Docker `ozon`, в .exe `127.0.0.1:8775`; магазин по Client-Id) → фоновая
  `start_watch`/`tick` раз в минуту: задача «Характеристик» (`/api/ext/job`), потом модерация в Озоне своим ключом
  (`/v3/product/info/list` по `offer_id`, раз в `CHECK_EVERY`) → `replace_skus` → `CREATE` (= `api_batch_create`). Отклонили —
  `declined`, ждём пользователя («Создать без отклонённых» — `drop_variants`, «Отменить»). Записи — `DATA/newcards/<магазин>/`,
  в интерфейсе — блок над списком «Партии» (`ncHtml`, `/api/newcards/list|action`). Демо — `MockOzon.demo_create`
  (`MOCK_DECLINE`). На настоящем Озоне не проверено. Тесты — `tests/test_newcards.py`.
- Черновики формы на сервере: `storage.*_draft`, `/api/drafts`, `/api/draft/*`; у формы `D.draft_id` — автосохранение (`syncDraft`).
  Дальше по плану: мониторинг после запуска и бэктест.
- `planning.py` — вкладка «Планирование» (3.0.0): `shop_plan` по магазину (товар — `plan_card` по кластерам, партия —
  `plan_batch` по кривой образцов × k и по объёмам), `_finish` — статус/заказать до/разрыв, `todo` — «Что сделать сегодня»;
  `/api/plan/overview`, `/api/plan/manual` (`plan_manual` в магазине); настройки `plan_*` в `DEFAULT_RULES`.
  Заявки «Статистики Ozon» 1.9.0 — `supply_data`: поставка = (order_id, supply_id), JOIN состава по (shop, order_id,
  supply_id), `is_closed`, `eta_date`, `accepted_date`; что едет — витрина `mart_supply_eta`, срок — `supply_lead_time`
  (orders ≥ 3). Партия в продаже (5.1.0): `recent_rates` — темп объёмов за `plan_recent_hours` (48) ч по часам суток,
  вес «платит» ±10%, опт (`plan_bulk_units`) — в расход, не в доли; цены менялись (`plan_price_change_pct`) — `mode` flat,
  иначе curve/decay; симуляция по часам от `data_times` (заказы до / остатки на, `data_at`), `lag` — «отстаёт/опережает»;
  конец партии = дата `plan_next_batch_pct` % проданного (5.3.0, пройдено — по объёмам), `day` = age + 1 (старт = д1), `age` — от старта. Фикстура `RB.SD7_REAL`/`build_sd7`, тесты `tests/test_plan_sd7.py`.
  Линейки (3.7.0): ровно `LINES` Микро/Юсб/ПБ; группа в линейке — `group_line`: выбор `plan_lines`
  ({группа: micro|usb|pb|""}) или шаблон `plan_line_rules` (по умолчанию `DEFAULT_LINE_RULES`), подсказка
  `guess_line` (само не включает); настройки — `line_settings`, `/api/plan/lines(/save)`, `loadLineSet`. Текущая партия
  линейки (нет с остатком — `last_gone`: последняя партия и почему её нет, 3.14.1), хвосты `tail_of` (без «отправить до»), созданная следующая `created_next`/`auto_next`, `sp["lines"]`.
  ПБ — `plan_batch(pb=…)`: цвет `color_of`, кривая/доли `pb_curve`. Только принятое на склад за `plan_supply_months` (2) календарных мес. (3.9.0): `last_acceptance`/`months_back`, фильтр в
  `shop_plan` до всех путей; ручное «Убрать» — `plan_hidden` магазина, `/api/plan/hide` (hide/вернуть), `sp["hidden"]`,
  у строк `offer_id`/`last_supply` (`plMeta`, `plHideBtn`, `plRenderHidden`); скрыли во время расчёта — `PLAN_AGAIN`.
  Тесты — `tests/test_plan_hidden.py`, приёмка в фикстурах — `ozon_data_fixture.accept/accept_all`. Товары (6.8.0) — все вне линеек с остатком или продажами
  и `in_plan`; карты и флешки (`BATCH_KINDS`) вне линеек — нет. Прибыль строки — `add_profit` (30 дн.). `arrive` — «приедет ≈». Интерфейс (6.8.0, `#plList`): строки
  `plRow`, три кластера/объёма `plSpots`, группы по срочности `plWhen`, сортировка `plSort`; `todo` — только для Telegram;
  таблица — в «Подробно таблицей». С 3.6.0 — только магазин, выбранный сверху; расчёт в фоне (`app.py`: `PLAN_JOB`,
  `start_plan_job`, расписание — каждый час в `PLAN_MINUTE` (:40) — `start_plan_watch`/`plan_tick`, результат —
  `DATA/plan/<id>.json`, `/api/plan/run`, `/api/plan/status`; `shop_plan(progress=…)`, полоса `plProgress`).
  Ускорение (3.6.1): `NB.memo()` на весь `shop_plan` — группы и профили образцов один раз (`_load_group`, `profile_of`);
  хвосты линеек — `plan_batch(light=True)`; не изменилось ничего (`_plan_sig`) — прошлый результат (`same`). Схема в тестах — `SUPPLY_DDL` (копия `ozondata/db.py`). Товар кончается, когда кластеры без товара
  дают ≥ `soldout_out_share` спроса (`days_all` — весь остаток); партия: «отправить до» от даты `plan_next_batch_pct` %,
  «продано» без отмен. Тесты — `tests/test_planning.py`.
- `pricing.py` — вкладка «Цены» (6.0.0): совет по ценам партии к дате окончания; в Озон — только по кнопке, через «Характеристики». `plan`/`solve`/`forecast` —
  формулы ТЗ (контрольные таблицы — `tests/test_pricing.py`), `chain` — темп по окнам между изменениями цен и скидки, `batch_plan` —
  данные из ozon_data, `load_fees` — доля цены после удержаний по начислениям (6.1.0), `limits_of`/`reach_date`/`compare` — пределы и недостижимый срок (6.3.0), `stock_now` — одно число остатка, `overview`; настройки партий — `DATA/prices/<id>.json` (`save_set`). Свежие данные — `ask_fresh` → «Статистика
  Ozon» 2.3.0+ `/api/fresh` (`stat_url`: `OZON_STAT_URL`, на сервере `http://ozon_data:8765`, сеть Docker `ozon`). `/api/prices/overview|set|report`,
  в `app.js` — `loadPrices` (сначала сбор, потом расчёт; `PR_SEQ` — чья загрузка последняя)/`prReport` (ждёт отчёт с оплатой
  покупателя и пересчитывает, 6.4.0)/`renderPrices`/`prEdit`. «Применить цены» (6.5.0) — `prApply` → `/api/prices/apply` → `apply_prices` →
  «Характеристики» `/api/ext/prices`; тесты — `tests/test_prices_apply.py`; после изменения цен советов нет — `hold_of`/`with_applied` (6.5.1). 6.6.0: дата по умолчанию хранится (`auto_end`), `end_ask`/`calc_end`, возвраты — `returns_flow` (`stock_log`, по умолчанию выключены: `price_returns`, `use_back`), `tried_prices`, `price_early_weight`. Демо — пример 7сд.
  6.9.0: другие товары (`goods`, `line` «goods», ключ — группа или `sku:N`): без своей даты `idle` (цены не меняются), вид `goods_kind` →
  `goods_eps` (b = ε), темп `goods_prior` + вес 3 дня, ожидание `GOODS_WAIT_H`, `dir` (только вверх/вниз); тесты — `tests/test_prices_goods.py`.
- Скорость чтения базы (6.14.1): остатки товара — только с условием `DM.snap_days` (индекс `snap_stock_cluster` — магазин, день, товар: без
  списка дней читаются снимки всего магазина); заказы товара за период — `+date_msk`, группировка тоже `+date_msk` (иначе берётся индекс по
  дням). Названия, первые/последние продажи, штуки по SKU — `NB.sku_stats` (один раз на базу, `STATS`), не свой запрос. Тесты — `tests/test_speed.py`.
- Шкала долгих расчётов (3.15.0): `progress.py` — `PR.start` (фон), `PR.report(сделано, всего, подпись)` из любого места
  расчёта (репортёр привязан к потоку), `PR.part(a, b)` — вложенный расчёт; `{"_job": 1}` в теле запроса к маршруту из
  `JOBABLE` → `{job}`, ход — `/api/job/status`; в `app.js` — `apiJob(путь, тело, заголовок)`, панель `#jobBox`.
- Telegram-бот (6.2.0): `tgbot.py`, один на все магазины, запускается только на сервере (`serve_server_mode`). Сам ничего не
  считает: реклама — `alerts.json` «Статистики» (`ads_tick`, повтор при росте × 1,5; «скрыть везде» — `pricing._stat`), сводка,
  партии и товары — сохранённый расчёт «Планирования» (`TG.PLAN`/`PLAN_SLOT` задаёт app.py), `discount_note` — `discount_curve`.
  Данные — `DATA/telegram.json` (токен: не отдавать в интерфейс и `/export`) и `telegram_state.json` (очередь `outbox`,
  что показано). Привязка — одноразовый код в ссылке. `/api/telegram/*`, `loadTg` в app.js. В РФ api.telegram.org бывает
  закрыт — `proxy` (только HTTP) или `api_url`. С настоящим Telegram не проверено. Тесты — `tests/test_tgbot.py`.
- «Статистика Ozon» (2.21.0+, вкладка «Финансы») берёт партии: `/api/ext/supplies` {client_id} → {batches: [{id, name, date, order_ids}]}
  (`app.api_ext_supplies`, только чтение, сеть Docker `ozon`; партия там — одна поставка). Тест — `tests/test_ext_supplies.py`.
- `xlsx.py` — импорт/шаблон Excel без зависимостей. `ozon_api.py` — клиент Озона. `mock_ozon.py` — демо-Озон.
- `static/` — интерфейс (один `app.js`). `fonts/DejaVuSans-Bold.ttf` — кириллица в PDF.

## Сервер пользователя
- OpenMediaVault 8 (Debian 13, Intel Xeon E3-1225 v5 (Skylake, 4 ядра, AVX2, графика P530 с Quick Sync), 8 ГБ DDR4, плата на чипсете C232/C236, amd64; до 12.2026 — Pentium E2180), контейнеры через плагин Compose в веб-интерфейсе (не из консоли).
- `server/compose.yml`: порт `127.0.0.1:8767:8765`, данные `/srv/dev-disk-by-uuid-9e04cc1f-10cc-4f8f-a469-0c7579a5c598/config/postavka/data`,
  `stop_grace_period: 60s`. Доступ через Tailscale (контейнер `tailscale`): `https://kucha.tailc40790.ts.net:8443/`.
- **`tailscale serve reset` делать нельзя** — там правило другого приложения (Ozon rFBS, порт 8766 и путь `/`).

## Особенности Озона (выяснено на практике)
- Этикетки грузомест бывают горизонтальные и повёрнутые на вертикальной странице — место для «N шт» ищется по тексту.
- Артикулы для грузомест берутся из состава заявки (`sync_supply_items`), иначе бывает SUPPLY_ITEM_NOT_FOUND.
- Коробки только моно (один товар в грузоместе).
- Сколько Озон пускает в кластер — в ответе `/v2/draft/create/info`: у склада `availability_status.state`
  (`FULL_AVAILABLE` + `bundle_id`; `NOT_AVAILABLE` + `restricted_bundle_id`, причина `NOT_AVAILABLE_MATRIX`), состав —
  `/v1/supply-order/bundle`. Не всё — `check_capacity` останавливает город с `s["limit"]`, выбор — `apply_limit`
  (`items_plan`/`boxes_plan` — штрихкоды по плану). Частичный случай (`PARTIAL_…` с обоими bundle) на настоящем Озоне не видели.
  `NOT_AVAILABLE_MATRIX` на всё, а кабинет пускает часть (Калининград 16 из 20, число API не даёт) — `probe_matrix`:
  пробные черновики делением пополам до `FULL_AVAILABLE`, дальше тот же `limit` (3.11.2).
  «Заменить кластер» и во время создания (4.6.0): `redirectable`/`check_redirectable` (не при status supply), в работе —
  `redirect_wanted`/`check_redirect` → `Redirected` в `safe` → `take_replacements`; сценарий `redirect_live`.
  «Заменить кластер» (`askReplace`) — рекомендованный кластер ★ по спросу: `/api/batch/recommend` → `app.replace_options`
  (`demand.plan` на все штуки товаров партии без непринятых кластеров минус уже едущее в партии; 3.12.0).
- Отказ при создании заявки (4xx) — заявки точно нет; отметка `submitting` защищает от дублей при перезапуске.
- **Не проверено на настоящем Озоне** (формат взят из уведомлений, документация docs.ozon.ru из облака недоступна):
  `/v3/supply-order/list` (поиск поставки по номеру), `/v1/supply-order/content/update` (изменение состава заявки,
  `/validation` — какие товары склад не принял).
  Если падают — просить у пользователя текст ошибки или строки из `api.log` в папке партии.

## Договорённости по интерфейсу
- Внешний экран iPhone Duo (466×678): справа система держит полосу 84 px (`env(safe-area-inset-right)`; вырез, часы, заряд — до ~250 px сверху).
  `static/duo.js` + `static/duo.css` — одинаковые в пяти программах (правишь — копируй во все): `html.duo-in` — полоса есть, содержимое левее;
  `html.duo` — в приложении с экрана «Домой» вкладки `.tabs [data-tab]` стоят кнопками в полосе. Новая вкладка — добавить значок в `ICON`. Всё с `position: fixed` — отступ `--duo-r`.
- Мобильная версия (телефон и iPhone Duo: 382 / 669 / 951 px): `static/mobile.js` + `static/mobile.css` — общие для «Поставок», «Статистики» и «Характеристик» (правишь `mobile.js` — меняй во всех трёх). Пояснения под «?», настройки свёрнуты (`window.M_CFG` в index.html), вторичные поля строк — `tr[data-mk]` + `.m-row-btn`. Новые второстепенные поля и длинные тексты на телефоне не показывать сразу.
  С 6.11.0 на телефоне «Поставок» пояснений и «?» нет вовсе, `#dist` — настоящая таблица (кнопки строки — `tr.m-act` по нажатию на `.cls`, на 382 px при 6+ товарах прячется «Всего»). Пояснения в интерфейсе — не писать длинных (пользователь просил кратко или никак); на телефоне прятать классом `.expl`.
- «По товарам»: грузоместа товара (`cargo_sizes`, `.bc-s`, 6.15.0) — сбоку, высоту строки не увеличивать; «Этикетки» на телефоне — строки `.rp-grid`, не карточки. Только города с созданной заявкой; страницы в обратном порядке и перевёрнуты на 180°;
  коробки — по размеру (в файле сверху самые большие всех городов; `barcode_box_plan` = `cargo_plan`, 3.2.1);
  перед городом — информационная этикетка; в «Грузоместах» первый лист (в конце файла) — короткое имя товара.
- Порядок кластеров по умолчанию: Москва, Екатеринбург, СПб, Ростов, Казань, Воронеж, Уфа, Краснодар, Саратов,
  Самара, Невинномысск, Ярославль, Тюмень, Оренбург, Пермь, Тверь, Калининград; перестановка запоминается в магазине.
- Мобильная версия — `@media (max-width: 700px)` в конце `style.css`: таблицы `.grid` становятся карточками, подпись ячейки — атрибут `data-l` у `<td>` (`class="full"` — во всю ширину). Новые столбцы таблиц — с `data-l`.
- PDF для печати («Штрихкоды», «Грузоместа», этикетки) — через `static/print.html` (`printUrl`, ссылки `data-print`, 4.7.0):
  PDF в скрытом фрейме, окно печати сразу, вкладка закрывается после закрытия окна печати (Chrome — по фокусу/мыши).
- Режим «Наборами» убран по просьбе пользователя — не возвращать.
