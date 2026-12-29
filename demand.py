"""Расчёт поставки по спросу: сколько штук каждого товара в какой кластер.

Данные — база программы «Статистика Ozon» (ozon_data, SQLite), только чтение:
  hist_posting_item + hist_posting — заказы FBO: дата, SKU, шт, статус, кластер доставки и отгрузки;
  snap_stock_cluster — остатки по кластерам на каждый день (доступно, в пути, в заявках…).

Ход расчёта (режим «пополнение», для каждого SKU отдельно):
  1. спрос по кластерам доставки (кластер покупателя, cluster_to), шт/день: заказы вместе с отменами за
     demand_window_days, вес по давности (полураспад half_life_days); не учитываются дни без товара во всех
     кластерах, дни из exclusions (или с пониженным весом) и неполные дни кластера — когда в кластерах, из которых
     его обслуживают, остаток меньше partial_day_pct % его спроса или товар там кончился в течение дня;
  2. кластеры доставки → кластеры отгрузки: cluster_map, иначе тот же кластер, иначе — откуда
     Озон фактически возил туда (cluster_from);
  3. поправки: local_uplift (кроме no_uplift), min_share;
  4. запас к приезду поставки — по дням: доступно + возвраты × доля возврата в продажу (returns_by_kind) сразу,
     свои заявки с датой прихода (mart_supply_eta «Статистики Ozon» 1.9) — в свой день, остальное «в пути»
     (заявки без таймслота, перемещения Озона) — по допущению undated_transit: now — сразу, never — не придёт;
     каждый день минус спрос, остаток не меньше 0 (дни без товара не дают «долга»); приход дня — до продаж дня;
     кластеры из skip_clusters и с запретом приёмки на день прибытия (cluster_bans, ±1 день) — не возим;
  5. «долив до уровня»: общий уровень L дней, каждому кластеру столько, чтобы товар не кончился L дней после
     приезда (с учётом своих заявок, которые придут позже): без поздних приходов — max(0, спрос × L − запас);
  6. округление по коробкам (кратность) методом наибольших остатков, неполная коробка — в dump-кластер.

Все правила — в DEFAULT_RULES, у магазина хранится своя копия (правится в «Настройках»).
"""
import functools
import json
import math
import os
import re
import sqlite3
import urllib.request
from datetime import date, timedelta

import progress as PR
from planner import unit_of

DEFAULT_DB = "/ozon_data/ozon.db"      # папка ozon_data подключается к контейнеру (server/compose.yml)

DEFAULT_RULES = {
    "demand_window_days": 60,
    "half_life_days": 14,
    "count_cancelled": True,
    "in_stock_only": True,
    "lead_time_days": 7,
    "stock_include_valid": True,
    "cluster_map": {
        "Новосибирск": {"Екатеринбург": 1},
        "Омск": {"Екатеринбург": 1},
        "Красноярск": {"Екатеринбург": 1},
        "Махачкала": {"Невинномысск": 1},
        "Дальний Восток": {"Екатеринбург": 0.5, "Уфа": 0.5},
    },
    "local_uplift": {"Самара": 1.25},
    "no_uplift": ["Беларусь"],
    "min_share": {"Калининград": 0.8},
    "min_units_per_cluster": 5,
    "small_cluster": "round",
    "rounding_dump_cluster": "Москва",
    "exclusions": [],
    "partial_day_pct": 25,
    "returns_factor": 0.45,
    "returns_by_kind": {"card": 0.34, "flash": 0.17, "powerbank": 0.88, "camera": 0.98, "gamepad": 0.98},
    "undated_transit": "now",
    "price_band_pct": 10,
    "price_off_weight": 0.3,
    "sale_day_weight": 0.3,
    "low_own_uplift": 1.3,
    "cancel_warn_pp": 10,
    "cancel_warn_min_orders": 50,
    "skip_clusters": ["Беларусь"],
    "cluster_bans": [],
    "uplift_window_days": 180,
    # режим «Новая партия» (newbatch.py)
    "promo_drop_pct": 20,
    "launch_dates": {},
    "target_days": 14,
    "max_days": 21,
    "sell_through": 0.85,
    "ref_half_life_days": 90,
    "variant_out_pct": 15,
    "share_price_pct": 10,
    "tail_sale_pct": 70,
    "tail_left_pct": 15,
    "variant_low_units": 5,
    "variant_low_orders_pct": 30,
    "sale_calendar": [{"name": "11.11", "from": "11-11", "to": "11-11", "affects": "both"},
                      {"name": "Чёрная пятница", "black_friday": 0, "days": 4, "affects": "volume"}],
    "share_min_days": 5,
    "soldout_stock_pct": 20,
    "soldout_sold_pct": 80,
    "soldout_out_share": 40,
    "auto_ref_days": 60,
    "auto_ref_max": 4,
    "auto_size_min_days": 6,
    "auto_size_peak_pct": 60,
    "share_gap_rub": 150,
    "filled_curve_weight": 0.3,
    "soldout_decay": 0.93,
    "purchase_step": 1,
    # рекомендованное количество при вводе SKU (шаг 1): на сколько дней, по категориям Озона
    "rec_days": 30,
    "rec_days_by_cat": {},
    # раздел «Планирование» (planning.py)
    "plan_buffer_days": 2,
    "plan_warn_days": 7,
    "plan_frozen_days": 45,
    "plan_low_units": 200,
    "plan_next_batch_pct": 75,
    "plan_supply_months": 2,
    "plan_lead_skip": [{"from": "11-11", "to": "11-30"}],
    "plan_lead_arrive_pct": 80,
    "plan_recent_hours": 48,
    "plan_recent_min_units": 30,
    "plan_bulk_units": 3,
    "plan_price_change_pct": 3,
    "plan_lag_days": 3,
    "price_b": 3.5,
    "price_eps": 1.5,
    "price_eps_goods": 1.8,
    "price_eps_gamepad": 2.5,
    "price_leftover": 200,
    "price_days": 12,
    "price_returns": 0,
    "price_early_weight": 5,
    "price_step_down": 15,
    "price_step_up": 10,
}

RULES_HELP = {
    "demand_window_days": "За сколько последних дней брать заказы",
    "half_life_days": "Через сколько дней вес заказа уменьшается вдвое (свежие заказы важнее)",
    "count_cancelled": "Считать отменённые заказы спросом (true) или нет (false)",
    "in_stock_only": "Учитывать только дни, когда товар был в наличии",
    "lead_time_days": "Сколько дней до прибытия поставки на склад — всё это время товар продаётся",
    "stock_include_valid": "Добавлять к запасу «готовится к продаже»",
    "cluster_map": "Кластер доставки → кластеры отгрузки с долями",
    "local_uplift": "Надбавка к спросу кластера (1.25 = +25%), например для нового кластера",
    "no_uplift": "Кластеры, к которым надбавка не применяется",
    "min_share": "Минимальная доля кластера в спросе, %",
    "min_units_per_cluster": "Меньше скольких штук в кластер не отправлять (0 — без ограничения)",
    "small_cluster": "Кластер, которому положено меньше коробки: round — решит округление, zero — 0, box — одна коробка",
    "rounding_dump_cluster": "Куда отправлять неполную коробку (остаток округления)",
    "exclusions": "Календарь событий: [{\"sku\": \"…\" или \"*\" (или \"group\": \"группа из «Статистики Ozon»\" — только для новой партии), \"from\": \"2026-11-11\", \"to\": \"2026-11-11\", \"reason\": \"распродажа 11.11\", \"weight\": 0 — исключить (по умолчанию) или 0.5 — учитывать с половинным весом, \"after_days\": 3 — сколько дней после тоже (так же)}]",
    "partial_day_pct": "Неполный день кластера: остаток в кластерах, откуда его обслуживают, меньше стольких % его среднего спроса в день (или товар там кончился за день) — день не учитывается в спросе этого кластера",
    "price_band_pct": "По спросу: коридор цены для покупателя, %: дни, когда «платит» отличалась от текущей больше, учитываются с весом price_off_weight (не для карт памяти и флешек)",
    "price_off_weight": "По спросу: вес дней с другой ценой для покупателя (0 — не учитывать, 1 — как обычные дни). Дней в коридоре меньше 7 — все дни как обычно, с предупреждением",
    "sale_day_weight": "По спросу: вес дней распродаж Озона из sale_calendar (affects both/volume), 0 — не учитывать, 1 — как обычные дни",
    "low_own_uplift": "По спросу: кластер, где своего товара почти не было (полных дней меньше 7), — спрос × оценка надбавки кластера, а без неё × столько",
    "rec_days": "Шаг 1: при вводе SKU под «Закуплено» — рекомендованное количество на столько дней (как «По спросу» на N дней). Для категорий без своего числа",
    "rec_days_by_cat": "Шаг 1: дни рекомендованного количества по категориям Озона (тип товара из «Статистики Ozon»): {\"Карта памяти\": 21, \"Флеш-накопитель USB\": 14}",
    "plan_buffer_days": "Планирование: запас дней в «Отправить до» = кончится − срок доставки (lead_time_days) − столько дней",
    "plan_warn_days": "Планирование: за сколько дней до «Отправить до» строка жёлтая («скоро решать»)",
    "plan_frozen_days": "Планирование: запас в кластере больше стольких дней — «заморожено» (можно не возить туда / перераспределить)",
    "plan_low_units": "Планирование: у объёма партии меньше стольких штук на всех складах — карточка проседает в поиске",
    "plan_next_batch_pct": "Планирование: партия «кончилась», когда продано столько % её штук, — к этому дню должна приехать следующая («Отправить до» = эта дата − срок − запас). Уже пройдено — конец по объёмам (soldout_out_share % спроса)",
    "returns_by_kind": "По спросу: доля «возвращаются от покупателей», которая вернётся в продажу, по виду товара (из оборотной ведомости 01.10–07.12: карты 0,34, флешки 0,17, повербанки Discon 0,88, камеры и геймпады 0,98; у birshop по умолчанию повербанки 0,42). Виды: card — карты памяти, flash — флешки, powerbank — повербанки, camera — камеры и видеоняни, gamepad — геймпады. Своя доля у товара (Настройки → Товары) важнее; вид не понятен — returns_factor",
    "undated_transit": "По спросу: что считать с «в пути», у которого нет даты прихода (перемещения Озона, заявки без таймслота): now — доступно сразу (как до 3.8), never — не придёт до конца срока. Свои заявки с таймслотом считаются по дате. В окне «По спросу» можно переключить для одного расчёта",
    "plan_lead_arrive_pct": "Планирование: партия считается приехавшей, когда в продаже столько % её штук (срок доставки по заявкам)",
    "plan_lead_skip": "Планирование: поставки, отгруженные в эти дни, не берутся в срок доставки (очереди распродаж): [{\"from\": \"ММ-ДД\", \"to\": \"ММ-ДД\"}]",
    "plan_recent_hours": "Планирование, партия в продаже: темп каждого объёма — за столько последних полных часов (час суток к тому же часу: ночь не тянет сутки вниз)",
    "plan_recent_min_units": "Планирование: меньше стольких штук за эти часы — темп по-старому (кривая образцов / последние дни)",
    "plan_bulk_units": "Планирование: опт — столько и больше штук одного артикула в одном заказе; опт уменьшает остаток, но не входит в доли спроса",
    "plan_price_change_pct": "Планирование: цена продавца или покупателя за последние часы окна менялась больше чем на столько % — прогноз ровно по этому темпу, без кривой затухания",
    "plan_lag_days": "Планирование: объём кончается на столько дней позже (раньше) остальных — подсказка снизить (поднять) цену",
    "price_b": "Цены: насколько легко покупатели переходят между объёмами партии (от 2 до 5; больше — цены двигаются мягче)",
    "price_eps": "Цены: насколько общий спрос партии зависит от цен (от 0.8 до 1.9 и меньше price_b)",
    "price_eps_goods": "Цены: насколько спрос других товаров (не партий) зависит от их цены (от 0.8 до 3.5; камеры и регистраторы — тоже здесь)",
    "price_eps_gamepad": "Цены: то же для геймпадов и джойстиков (от 0.8 до 3.5)",
    "price_leftover": "Цены: сколько штук партии можно оставить непроданными к дате окончания, если для партии не вписано своё",
    "price_days": "Цены: дата окончания партии, пока вы не поставили свою, — через столько дней от старта, в 08:00",
    "price_returns": "Цены: учитывать возвраты в продажу (отмены, невыкупы) в нужном темпе и дате окончания: 1 — да, 0 — только показывать. У партии можно переключить отдельно",
    "price_early_weight": "Цены: первые 6 часов после изменения цен — сколько заказов весит прогноз против факта (5 — как обычно; больше — медленнее верим первым часам)",
    "price_step_down": "Цены: на сколько % самое большее снижать цену за один раз",
    "price_step_up": "Цены: на сколько % самое большее поднимать цену за один раз",
    "plan_supply_months": "Планирование: только товары, принятые на склад Озона за столько последних календарных месяцев (от последней подтверждённой приёмки SKU)",
    "returns_factor": "Какую долю товаров «возвращаются от покупателей» считать запасом к приезду поставки (0.45 = 45%): возврат идёт до склада 1–3 недели, часть не годится к продаже",
    "cancel_warn_pp": "Предупреждать, если отмен в кластере больше, чем в среднем по товару, на столько процентных пунктов",
    "cancel_warn_min_orders": "…и в кластере не меньше стольких заказов",
    "skip_clusters": "Кластеры, куда никогда не возим (в расчёте их не будет, даже после пересчёта)",
    "cluster_bans": "Разовые запреты приёмки: [{\"cluster\": \"Казань\", \"from\": \"2026-12-10\", \"to\": \"2026-12-20\", \"reason\": \"…\"}] — действует, если поставка приезжает в эти дни (сегодня + lead_time_days, ±1 день)",
    "uplift_window_days": "За сколько дней считать оценку надбавки кластеров (только показывается; применяется local_uplift)",
    "promo_drop_pct": "Новая партия: старт продаж — первый день, когда цена продавца ниже цены первой продажи на столько %",
    "launch_dates": "Новая партия: дата старта вручную, по группе: {\"2026-11-20\": \"2026-11-24\"}",
    "target_days": "Новая партия: за сколько дней от старта должна продаться партия",
    "max_days": "Новая партия: сколько дней от старта смотреть у партий-образцов",
    "sell_through": "Новая партия: какая доля партии должна продаться к target_days (0.85 = 85%)",
    "ref_half_life_days": "Новая партия: через сколько дней вес образца уменьшается вдвое (свежие партии важнее)",
    "purchase_step": "Кратность закупки по умолчанию, шт: «Новая партия» и «По спросу» (закупка на N дней) округляют количество товара до кратного (флешки и карты памяти — 10). У товара своя — Настройки → Товары → «Кратность закупки»; товар «Кратно» коробке — ещё и кратно коробке",
    "variant_out_pct": "Новая партия: объём образца «кончился», когда его суммарный остаток меньше стольких % наибольшего (или в большинстве кластеров меньше variant_low_units шт / дня спроса) — с этого дня объём в доли не берётся",
    "share_price_pct": "Новая партия: своя цена объёма ушла от стартовой больше чем на столько % — только пометка «цена менялась: X → Y с дN» (отсекают лишь «перевёрнутые» цены: объём не дешевле следующего большего или не дороже меньшего); тот же порог — цена объёма против других образцов и новой партии",
    "tail_sale_pct": "Новая партия: распродажа — цена объёма не выше стольких % его стартовой (70 — падение на 30%+, считается только после старта): объём дальше не берётся в доли; так у половины объёмов и больше — «распродажа партии», окно образца кончается для всех",
    "variant_low_orders_pct": "Новая партия: без снимка остатков объём «кончился», когда его доля в заказах дня меньше стольких % его обычной доли (по первым 5 дням окна) 2 дня подряд (только для объёмов от 20 шт/день; не в день смены его цены и не когда упали все объёмы)",
    "tail_left_pct": "Новая партия: распродажа хвоста — «долю уменьшить», только если она началась на 2+ дня раньше медианы по объёмам или на её старте осталось больше стольких % наибольшего остатка объёма; иначе это обычный конец партии",
    "variant_low_units": "Новая партия: в кластере объёма образца «нет», если там меньше стольких штук или меньше дня спроса этого кластера; «кончился» — когда так в больше чем половине кластеров, где он был",
    "sale_calendar": "Новая партия: распродажи Озона каждый год; affects — что они режут: both (объёмы и доли), volume (только кривую/размер), shares (только доли): [{\"name\": \"11.11\", \"from\": \"11-11\", \"to\": \"11-11\", \"affects\": \"both\"}, {\"name\": \"Чёрная пятница\", \"black_friday\": 0, \"days\": 4, \"affects\": \"volume\"}]",
    "share_min_days": "Новая партия: окно долей образца короче стольких дней — доли ненадёжны, вес образца в долях уменьшается пропорционально (3 дня из 5 — 60%)",
    "soldout_stock_pct": "Новая партия: образец «распродан» с дня, когда суммарный остаток группы меньше стольких % наибольшего — дальше продажи падают из-за конца товара, эти дни досчитываются",
    "share_gap_rub": "Новая партия: цены новой партии известны — вес образца в долях × 0,85 (не ниже 0,4) за каждую пару соседних объёмов, где разница цен у образца отличается от новой партии больше чем на столько ₽",
    "auto_ref_days": "Новая партия, подбор образцов: брать прошлые партии со стартом не раньше стольких дней назад",
    "auto_ref_max": "Новая партия, подбор образцов: сколько самых свежих партий брать для долей объёмов (нужно окно долей от 3 дней и от 300 заказов)",
    "auto_size_min_days": "Новая партия, подбор образцов: сколько дней реальных продаж (до «распродан» / конца окна, праздники в счёт) нужно партии, чтобы брать её в размер (берутся до 3 самых свежих)",
    "auto_size_peak_pct": "Новая партия, подбор образцов: партия с пиком продаж меньше стольких % от наибольшего пика кандидатов — только в доли, не в размер (кроме самой свежей — тогда предупреждение)",
    "soldout_out_share": "Новая партия: образец «распродан» и с дня, когда кончившиеся объёмы вместе занимают столько % его долей",
    "filled_curve_weight": "Новая партия: вес досчитанного дня образца в средней кривой (реальный день — 1); если реальных данных в этот день нет ни у одного образца — веса обычные",
    "soldout_sold_pct": "Новая партия: образец «распродан» с дня, когда продано больше стольких % партии (партия — остаток по снимку + продано до него)",
    "soldout_decay": "Новая партия: досчёт дней после распродажи образца — меньшее из последнего полного дня и среднего трёх последних × столько в каждый следующий день",
}


class DemandError(ValueError):
    pass


@functools.lru_cache(maxsize=8192)
def _norm(s):
    return re.sub(r"[^0-9a-zа-я]+", "", s.lower().replace("ё", "е"))


def norm(name):
    return _norm(str(name or ""))


def match_cluster(name, clusters):
    """Кластер отгрузки (из списка {id, name}) по названию: точное совпадение, затем вхождение."""
    n = norm(name)
    if not n:
        return None
    for c in clusters:
        if norm(c["name"]) == n:
            return c
    hits = [c for c in clusters if n in norm(c["name"]) or norm(c["name"]) in n]
    return min(hits, key=lambda c: len(c["name"])) if hits else None


def merged_rules(rules):
    out = json.loads(json.dumps(DEFAULT_RULES))
    for k, v in (rules or {}).items():
        if k == "returns_by_kind" and isinstance(v, dict):
            out[k] = dict(out[k], **v)
        elif k in out:
            out[k] = v
    return out


# убранные правила: в сохранённых настройках магазина остаются, при проверке молча отбрасываются
# (plan_top_n / plan_top_count — сколько самых продаваемых брать в план; с 6.8.0 берутся все товары)
RETIRED_RULES = {"plan_top_n", "plan_top_count", "plan_top_days", "plan_end_pct"}


def check_rules(rules):
    """Проверяет правила, присланные из «Настроек». Возвращает их в чистом виде или DemandError."""
    if not isinstance(rules, dict):
        raise DemandError("Правила — это объект {…}")
    rules = {k: v for k, v in rules.items() if k not in RETIRED_RULES}
    bad = [k for k in rules if k not in DEFAULT_RULES]
    if bad:
        raise DemandError("Неизвестные правила: " + ", ".join(bad))
    r = merged_rules(rules)
    for k in ("demand_window_days", "half_life_days", "lead_time_days", "min_units_per_cluster", "promo_drop_pct",
              "target_days", "max_days", "sell_through", "ref_half_life_days", "partial_day_pct", "returns_factor",
              "price_band_pct", "price_off_weight", "sale_day_weight", "low_own_uplift",
              "plan_buffer_days", "plan_warn_days", "plan_frozen_days", "plan_low_units", "plan_next_batch_pct",
              "plan_supply_months", "plan_lead_arrive_pct", "plan_recent_hours", "plan_recent_min_units", "plan_bulk_units",
              "plan_price_change_pct", "plan_lag_days", "price_b", "price_eps", "price_eps_goods", "price_eps_gamepad", "price_leftover", "price_days", "price_returns", "price_early_weight", "price_step_down", "price_step_up", "cancel_warn_pp", "cancel_warn_min_orders", "uplift_window_days", "variant_out_pct",
              "share_price_pct", "tail_sale_pct", "tail_left_pct", "share_min_days", "soldout_stock_pct",
              "soldout_sold_pct", "soldout_out_share", "auto_ref_days", "auto_ref_max", "auto_size_min_days",
              "auto_size_peak_pct", "share_gap_rub", "filled_curve_weight", "soldout_decay", "variant_low_units",
              "variant_low_orders_pct"):
        if not isinstance(r[k], (int, float)) or r[k] < 0:
            raise DemandError(f"{k}: нужно число не меньше 0")
    if r["demand_window_days"] < 7:
        raise DemandError("demand_window_days: не меньше 7 дней")
    for k in ("cluster_map", "local_uplift", "min_share"):
        if not isinstance(r[k], dict):
            raise DemandError(f"{k}: нужен объект {{\"кластер\": …}}")
    for src, dst in r["cluster_map"].items():
        if not isinstance(dst, dict) or not dst or any(not isinstance(v, (int, float)) or v < 0 for v in dst.values()):
            raise DemandError(f"cluster_map «{src}»: нужны доли вида {{\"Екатеринбург\": 0.5, \"Уфа\": 0.5}}")
    for k in ("local_uplift", "min_share"):
        for c, v in r[k].items():
            if not isinstance(v, (int, float)) or v < 0:
                raise DemandError(f"{k} «{c}»: нужно число")
    if not isinstance(r["rec_days"], (int, float)) or not 1 <= r["rec_days"] <= 365:
        raise DemandError("rec_days: число дней от 1 до 365")
    if not isinstance(r["rec_days_by_cat"], dict) or any(
            not isinstance(v, (int, float)) or not 1 <= v <= 365 for v in r["rec_days_by_cat"].values()):
        raise DemandError("rec_days_by_cat: {\"категория\": дней от 1 до 365}")
    if not isinstance(r["purchase_step"], int) or r["purchase_step"] < 1:
        raise DemandError("purchase_step: целое число не меньше 1")
    if not 0 < r["sell_through"] <= 1:
        raise DemandError("sell_through: доля от 0 до 1, например 0.85")
    if not r["target_days"] >= 1 or not r["max_days"] >= 3:
        raise DemandError("target_days — не меньше 1, max_days — не меньше 3")
    if not isinstance(r["launch_dates"], dict):
        raise DemandError("launch_dates: нужен объект {\"группа\": \"ГГГГ-ММ-ДД\"}")
    if r["small_cluster"] not in ("round", "zero", "box"):
        raise DemandError("small_cluster: round, zero или box")
    if not isinstance(r["no_uplift"], list) or not isinstance(r["exclusions"], list):
        raise DemandError("no_uplift и exclusions — списки […]")
    if not 2 <= r["price_b"] <= 5 or not .8 <= r["price_eps"] <= 1.9:
        raise DemandError("price_b — от 2 до 5, price_eps — от 0.8 до 1.9")
    if not all(.8 <= r[k] <= 3.5 for k in ("price_eps_goods", "price_eps_gamepad")):
        raise DemandError("price_eps_goods и price_eps_gamepad — от 0.8 до 3.5")
    if not 3 <= r["price_days"] <= 60 or r["price_returns"] not in (0, 1):
        raise DemandError("price_days — от 3 до 60, price_returns — 0 или 1")
    if r["price_step_down"] > 25 or r["price_step_up"] > 20:
        raise DemandError("price_step_down — не больше 25, price_step_up — не больше 20")
    if not 1 <= r["plan_lead_arrive_pct"] <= 100:
        raise DemandError("plan_lead_arrive_pct: процент от 1 до 100")
    if not isinstance(r["plan_lead_skip"], list) or any(
            not isinstance(e, dict) or not re.fullmatch(r"\d\d-\d\d", str(e.get("from", "")))
            or not re.fullmatch(r"\d\d-\d\d", str(e.get("to", ""))) for e in r["plan_lead_skip"]):
        raise DemandError("plan_lead_skip: список периодов {\"from\": \"ММ-ДД\", \"to\": \"ММ-ДД\"}")
    if not isinstance(r["sale_calendar"], list) or any(
            not isinstance(e, dict) or ("black_friday" not in e and not ("from" in e and "to" in e))
            for e in r["sale_calendar"]):
        raise DemandError("sale_calendar: список периодов {\"name\", \"from\": \"ММ-ДД\", \"to\": \"ММ-ДД\"} "
                          "или {\"name\", \"black_friday\": 0, \"days\": 4}")
    for e in list(r["exclusions"]) + list(r["sale_calendar"]):
        if isinstance(e, dict) and e.get("affects", "both") not in ("both", "volume", "shares"):
            raise DemandError("affects: both (размер и доли), volume (только размер) или shares (только доли)")
    for e in r["exclusions"]:
        if not isinstance(e, dict) or not _is_date(e.get("from")) or not _is_date(e.get("to")):
            raise DemandError("exclusions: у каждого периода нужны from и to (ГГГГ-ММ-ДД)")
        w = e.get("weight", 0)
        if not isinstance(w, (int, float)) or not 0 <= w <= 1:
            raise DemandError("exclusions: weight — от 0 (исключить) до 1")
        a = e.get("after_days", 0)
        if not isinstance(a, int) or a < 0:
            raise DemandError("exclusions: after_days — целое число дней не меньше 0")
    if r["price_off_weight"] > 1 or r["sale_day_weight"] > 1:
        raise DemandError("price_off_weight и sale_day_weight — от 0 до 1")
    if not isinstance(r["returns_by_kind"], dict) or any(
            not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in r["returns_by_kind"].values()):
        raise DemandError("returns_by_kind: {\"card\": 0.34, …} — доли от 0 до 1")
    if r["undated_transit"] not in ("now", "never"):
        raise DemandError("undated_transit: now (в пути без даты доступно сразу) или never (не придёт)")
    if r["partial_day_pct"] > 100 or r["returns_factor"] > 1:
        raise DemandError("partial_day_pct — от 0 до 100, returns_factor — от 0 до 1")
    if not isinstance(r["skip_clusters"], list) or not isinstance(r["cluster_bans"], list):
        raise DemandError("skip_clusters и cluster_bans — списки […]")
    for b in r["cluster_bans"]:
        if not isinstance(b, dict) or not b.get("cluster") or not _is_date(b.get("from")) or not _is_date(b.get("to")):
            raise DemandError("cluster_bans: у каждого запрета нужны cluster, from и to (ГГГГ-ММ-ДД)")
    return r


def _is_date(v):
    """«ГГГГ-ММ-ДД» или «ГГГГ-ММ-ДД ЧЧ:ММ» (время — для «Новой партии»: «с 25.11.2026 15:00»)."""
    v = str(v).strip().replace("T", " ")
    try:
        date.fromisoformat(v[:10])
        if len(v) > 10:
            h, m = v[11:16].split(":")
            return len(v) in (16, 19) and 0 <= int(h) < 24 and 0 <= int(m) < 60
        return len(v) == 10
    except ValueError:
        return False


# ------------------------------------------------------------------ база ozon_data
def db_path(profile=None):
    return ((profile or {}).get("ozon_data_db") or os.environ.get("OZON_DATA_DB") or DEFAULT_DB).strip()


def connect(path):
    if not os.path.isfile(path):
        raise DemandError(f"Не найдена база «Статистики Ozon»: {path}. На сервере папку ozon_data нужно "
                          f"подключить к контейнеру postavka (server/compose.yml), затем Pull и Up")
    uri = "file:" + urllib.request.pathname2url(os.path.abspath(path)) + "?mode=ro"
    c = sqlite3.connect(uri, uri=True, timeout=15)
    c.execute("PRAGMA query_only=1")
    c.execute("PRAGMA cache_size=-65536")       # 64 МБ на время расчёта (по умолчанию 2): страницы не читаются с диска снова
    return c


def shops_of(path):
    """Магазины в базе ozon_data: [{code, name, client_id}] (имена и Client-Id — из её shops.json)."""
    info = {}
    try:
        with open(os.path.join(os.path.dirname(path), "shops.json"), encoding="utf-8") as f:
            for s in json.load(f).get("shops") or []:
                info[s.get("code")] = {"name": s.get("name") or s.get("code"), "client_id": str(s.get("client_id") or "")}
    except (OSError, ValueError):
        pass
    c = connect(path)
    try:
        # от магазина к магазину по индексу, а не DISTINCT по всем заказам базы
        codes, x = [], c.execute("SELECT MIN(shop) FROM hist_posting_item").fetchone()[0]
        while x is not None:
            if c.execute("SELECT 1 FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' LIMIT 1", (x,)).fetchone():
                codes.append(x)
            x = c.execute("SELECT MIN(shop) FROM hist_posting_item WHERE shop > ?", (x,)).fetchone()[0]
    except sqlite3.Error as e:
        raise DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    return [dict(code=x, **info.get(x, {"name": x, "client_id": ""})) for x in sorted(set(codes) | set(info))]


def pick_shop(path, profile):
    """Магазин ozon_data для магазина «Поставок»: выбранный в настройках, иначе по Client-Id."""
    want = (profile or {}).get("ozon_data_shop")
    shops = shops_of(path)
    if want and any(s["code"] == want for s in shops):
        return want, shops
    cid = str((profile or {}).get("client_id") or "")
    hit = [s for s in shops if cid and s.get("client_id") == cid]
    if hit:
        return hit[0]["code"], shops
    if len(shops) == 1:
        return shops[0]["code"], shops
    raise DemandError("Не понятно, какой магазин «Статистики Ozon» брать — выберите его в «Настройках» → «Расчёт по спросу»")


def snap_days(c, shop, since=None, until=None):
    """Условие «AND date_msk IN (…)» со всеми днями снимков остатков магазина (с since по until) и его параметры.
    Индекс таблицы — (магазин, день, товар, …): со списком дней SQLite сразу берёт строки товара, а без него
    перебирает снимки всех товаров магазина за всё время. Дни не разобрать — без условия."""
    lo, hi = c.execute("SELECT (SELECT MIN(date_msk) FROM snap_stock_cluster WHERE shop = ?), "
                       "(SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ?)", (shop, shop)).fetchone()
    try:
        a, b = date.fromisoformat(max(lo, since or lo)), date.fromisoformat(min(hi, until or hi))
    except (TypeError, ValueError):
        return "", []
    days = [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]
    if len(days) > 5000:
        return "", []
    return f"AND date_msk IN ({','.join('?' * len(days))}) ", days


def load_sku(c, shop, sku, since, until, asof=None):
    """Заказы по дням и кластерам и остатки SKU из базы ozon_data. asof — дата расчёта: снимки позже неё не берутся
    (расчёт «на прошлую дату» видит только то, что было известно тогда).
    «+date_msk» — чтобы SQLite искал по товару, а не перебирал все строки магазина за период."""
    orders = c.execute(
        "SELECT i.date_msk, COALESCE(p.cluster_to, ''), COALESCE(p.cluster_from, ''), "
        "       (i.status = 'cancelled' OR p.status = 'cancelled'), SUM(i.quantity) "
        "FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        "WHERE i.shop = ? AND i.sku = ? AND i.scheme = 'FBO' AND +i.date_msk >= ? AND +i.date_msk <= ? "
        "GROUP BY 1, 2, 3, 4", (shop, int(sku), since, until)).fetchall()
    top = asof or "9999-12-31"
    cond, days = snap_days(c, shop, since, top)
    by_cluster = c.execute(
        f"SELECT date_msk, cluster_name, SUM(available) FROM snap_stock_cluster WHERE shop = ? AND sku = ? {cond}"
        "AND +date_msk >= ? AND +date_msk <= ? GROUP BY +date_msk, cluster_name",
        (shop, int(sku), *days, since, top)).fetchall()
    daily_stock = {}
    for d, _, v in by_cluster:
        daily_stock[d] = daily_stock.get(d, 0) + (v or 0)
    last = c.execute("SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ? AND sku = ? AND date_msk <= ?",
                     (shop, int(sku), top)).fetchone()[0]
    stock = []
    if last:
        ret = "SUM(returns_in)" if "returns_in" in _columns(c, "snap_stock_cluster") else "0"
        stock = c.execute(
            "SELECT cluster_name, SUM(available), SUM(valid), SUM(requested), SUM(transit), SUM(replenishment), "
            f"       MAX(ads_cluster), {ret} FROM snap_stock_cluster WHERE shop = ? AND sku = ? AND date_msk = ? "
            "GROUP BY cluster_name", (shop, int(sku), last)).fetchall()
    return orders, daily_stock, last, stock, by_cluster


def shop_last_snapshot(c, shop, asof):
    """Дата последнего снимка остатков магазина (любого товара) не позже asof — чтобы понять, что снимка SKU нет."""
    return c.execute("SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ? AND date_msk <= ?",
                     (shop, asof)).fetchone()[0]


def stock_state(sku_last, shop_last):
    """Состояние остатка SKU: ok — есть в последнем снимке магазина; stale — снимок SKU старее последнего снимка
    магазина (товар в нём не пришёл: может, 0 везде, может, не собрано); none — снимков SKU нет вовсе.
    stale и none — остаток неизвестен."""
    if not sku_last:
        return "none"
    if shop_last and sku_last < shop_last:
        return "stale"
    return "ok"


def load_inflows(c, shop, today, clusters):
    """Свои заявки на поставку с датой прихода из «Статистики Ozon» 1.9 (витрина mart_supply_eta, иначе незакрытые
    поставки hist_supply_order): {sku: [{cluster_id, date, qty, stage, number}]}. Таблиц нет — None.
    Витрина пересчитана позже даты расчёта (расчёт на прошлую дату) — None: тогда её состав ещё не был известен."""
    import planning as PL                       # planning сам импортирует demand — поэтому здесь
    try:
        if _has_table(c, "mart_supply_eta") and "computed_at" in _columns(c, "mart_supply_eta"):
            mx = c.execute("SELECT MAX(computed_at) FROM mart_supply_eta WHERE shop = ?", (shop,)).fetchone()[0]
            if mx and str(mx)[:10] > today.isoformat():
                return None
        sup = PL.supply_data(c, shop, today, clusters)
    except sqlite3.Error:
        return None
    if sup is None:
        return None
    out = {}
    for x in sup["open"]:
        for sku, q in (x.get("items") or {}).items():
            if q and x.get("cluster_id"):
                out.setdefault(str(sku), []).append({"cluster_id": str(x["cluster_id"]), "date": x.get("date"),
                                                     "qty": int(q), "stage": x.get("stage") or x.get("status") or "",
                                                     "number": x.get("number") or ""})
    return out


def _has_table(c, table):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _columns(c, table):
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def load_weeks(c, shop, skus, since):
    """Заказы SKU по дням: (sku, дата, кластер доставки, кластер отгрузки, шт) — для оценки надбавки кластеров."""
    skus = [int(s) for s in skus]
    if not skus:
        return []
    return c.execute(
        "SELECT i.sku, i.date_msk, COALESCE(p.cluster_to, ''), COALESCE(p.cluster_from, ''), SUM(i.quantity) "
        "FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        f"WHERE i.shop = ? AND i.scheme = 'FBO' AND i.date_msk >= ? AND i.sku IN ({','.join('?' * len(skus))}) "
        "GROUP BY 1, 2, 3, 4", (shop, since, *skus)).fetchall()


# ------------------------------------------------------------------ расчёт
def excl_hit(e, day):
    """День попадает в событие календаря: с from по to и ещё after_days дней после."""
    to = date.fromisoformat(str(e["to"])[:10]) + timedelta(days=int(e.get("after_days") or 0))
    return str(e["from"])[:10] <= day <= to.isoformat()


def day_weight(rules, sku, day):
    """Множитель веса дня по календарю: 1 — обычный день, 0 — исключён, между — учитывается слабее."""
    k = 1.0
    for e in rules["exclusions"]:
        if e.get("group") is not None:          # по группе — только в режиме «Новая партия»
            continue
        if str(e.get("sku") or "*") in ("*", str(sku)) and excl_hit(e, day):
            k = min(k, float(e.get("weight", 0) or 0))
    if rules.get("_sales", True) and sale_days(rules, day):
        k = min(k, float(rules["sale_day_weight"]))
    return k


def sale_days(rules, day):
    """Распродажа Озона из sale_calendar (affects both/volume) на этот день: название или None."""
    import newbatch as NB                        # newbatch сам импортирует demand — поэтому здесь
    for a, b, aff, name in NB._cal_spans(rules, int(day[:4])):
        if aff in ("both", "volume") and a[:10] <= day <= b[:10]:
            return name
    return None


def is_batch_kind(name):
    """Товар партиями (карты памяти, флешки) — у них цена для покупателя в «По спросу» не учитывается."""
    import newbatch as NB
    return NB.kind_of(name) in ("card", "flash")


RETURN_KINDS = {"card": "карты памяти", "flash": "флешки", "powerbank": "повербанки", "camera": "камеры",
                "gamepad": "геймпады"}
SHOP_RETURNS = {"birshop": {"powerbank": 0.42}}     # у birshop повербанки возвращаются в продажу хуже, чем у Discon


def returns_kind(name):
    """Вид товара для доли возвратов: повербанки, камеры, геймпады — по названию (раньше карт и флешек: в названии
    повербанка бывает «USB», у камеры — «карта памяти»), затем карты и флешки как в «Новой партии»."""
    n = str(name or "").lower().replace("ё", "е")
    if re.search(r"повер|павер|пауэр|power\s?bank|\bpb\b|\bпб\b|внешн\w* аккумулятор", n):
        return "powerbank"
    if re.search(r"геймпад|джойстик|gamepad|joystick", n):
        return "gamepad"
    if re.search(r"камер|видеонян|icsee|\bcam\b|camera", n):
        return "camera"
    import newbatch as NB
    return NB.kind_of(n)


def shop_returns(rules, raw, *names):
    """returns_by_kind с поправкой магазина (SHOP_RETURNS), если в настройках магазина своё не задано."""
    if "returns_by_kind" in (raw or {}):
        return rules
    for key, over in SHOP_RETURNS.items():
        if any(key in norm(x) for x in names if x):
            return dict(rules, returns_by_kind=dict(rules["returns_by_kind"], **over))
    return rules


def returns_share(prod, rules):
    """Доля возвратов, которая вернётся в продажу: своя у товара → по виду товара → returns_factor. → (доля, откуда)."""
    try:
        return min(1.0, max(0.0, float(prod["returns_factor"]))), "у товара"
    except (KeyError, TypeError, ValueError):
        pass
    k = returns_kind(prod.get("full_name") or prod.get("name") or "")
    v = (rules.get("returns_by_kind") or {}).get(k) if k else None
    if v is not None:
        return float(v), RETURN_KINDS.get(k, k)
    return float(rules["returns_factor"]), "общая настройка"


def load_prices(c, shop, sku, since, until):
    """Цена для покупателя по дням, ₽ за шт: медиана «оплачено покупателем» (hist_posting_item.customer_price)
    по заказам дня, с отменами (заказы за 1 ₽ — баллами — цены не показывают); дня без неё — средняя цена покупателя
    из витрины mart_daily_sku. {дата: ₽}."""
    out = {}
    if "customer_price" in _columns(c, "hist_posting_item"):
        per = {}
        for d, p, q in c.execute(
                "SELECT date_msk, customer_price, SUM(quantity) FROM hist_posting_item WHERE shop = ? AND sku = ? "
                "AND scheme = 'FBO' AND +date_msk >= ? AND +date_msk <= ? AND customer_price > 1 "
                "GROUP BY +date_msk, customer_price",
                (shop, int(sku), since, until)):
            per.setdefault(d, []).append((float(p), float(q or 0)))
        for d, lst in per.items():
            lst.sort()
            tot = sum(q for _, q in lst)
            acc, half = 0.0, tot / 2
            for i, (p, q) in enumerate(lst):        # медиана по штукам
                acc += q
                if acc > half:
                    out[d] = p
                    break
                if acc == half:
                    out[d] = (p + lst[i + 1][0]) / 2 if i + 1 < len(lst) else p
                    break
    cols = _columns(c, "mart_daily_sku")
    col = next((k for k in ("customer_order_price_avg", "customer_price_avg") if k in cols), None)
    if col:
        for d, p in c.execute(f"SELECT date_msk, {col} FROM mart_daily_sku WHERE shop = ? AND sku = ? "
                              f"AND date_msk >= ? AND date_msk <= ? AND {col} > 0", (shop, int(sku), since, until)):
            if p > 1:
                out.setdefault(d, float(p))
    return out


def load_seller_prices(c, shop, sku, since, until):
    """Цена продавца на конец дня из витрины mart_daily_sku — есть и у дней без заказов. {дата: ₽}; витрины нет — {}."""
    if not _columns(c, "mart_daily_sku") >= {"shop", "sku", "date_msk", "price_eod"}:
        return {}
    return {d: float(p) for d, p in c.execute(
        "SELECT date_msk, price_eod FROM mart_daily_sku WHERE shop = ? AND sku = ? AND date_msk >= ? AND date_msk <= ? "
        "AND price_eod > 0", (shop, int(sku), since, until))}


def real_start(start, first_sale, seller, rules):
    """Начало продаж без дней, когда товар уже лежал на складе, но стоял по цене-заглушке: до первого заказа цена
    продавца была выше цены дня первого заказа больше чем на promo_drop_pct %. → (дата, цена-заглушка или None)."""
    p0 = (seller or {}).get(first_sale)
    if not start or not first_sale or not p0:
        return start, None
    high = [d for d in seller if start <= d < first_sale
            and p0 <= seller[d] * (1 - float(rules["promo_drop_pct"]) / 100)]
    if not high:
        return start, None
    last = max(high)
    return (date.fromisoformat(last) + timedelta(days=1)).isoformat(), seller[last]


SHORT_BAND_K = 1.5          # дней с новой ценой мало: коридор шире — медиана дня по 2–5 заказам прыгает


def price_weights(prices, orders, rules, seller=None):
    """Вес дней по цене для покупателя: текущая — цена последнего дня с заказами; дни, где «платит» отличается
    больше чем на price_band_pct %, — × price_off_weight. В коридоре меньше 7 дней — без веса, с пометкой; но если
    история короткая и дней с новой ценой в ней не меньше, чем со старой (и не меньше 3), — с весом, коридор × 1,5.
    seller {дата: цена продавца} — для дней без заказов: была выше нынешней больше коридора — тот же вес.
    Возвращает ({дата: множитель}, сводка) или ({}, None), если цен нет."""
    sold = {d for d, *_r, q in orders if float(q or 0) > 0}
    days = sorted(d for d in prices if d in sold)
    if not days:
        return {}, None
    now = prices[days[-1]]
    band = float(rules["price_band_pct"]) / 100
    off = [d for d in days if abs(prices[d] / now - 1) > band + 1e-9]
    info = {"now": round(now), "day": days[-1], "band_pct": rules["price_band_pct"],
            "weight": float(rules["price_off_weight"]), "in_band": len(days) - len(off), "off": len(off)}
    if off and len(days) - len(off) < 7:
        band *= SHORT_BAND_K
        wide = [d for d in days if abs(prices[d] / now - 1) > band + 1e-9]
        n_in = len(days) - len(wide)
        if n_in < 3 or n_in < len(wide):
            avg = sum(prices[d] for d in days) / len(days)
            info.update(applied=False, change_pct=round((now / avg - 1) * 100))
            return {}, info
        off = wide
        info.update(short=True, band_pct=round(band * 100), in_band=n_in, off=len(off))
    # дни без заказов: цена покупателя неизвестна — по цене продавца (только выше нынешней: ноль продаж по высокой цене)
    s_now = (seller or {}).get(days[-1])
    idle = [d for d, p in (seller or {}).items() if d not in sold and s_now and p / s_now - 1 > band + 1e-9]
    if not off and not idle:
        return {}, info
    info["applied"] = True
    return {d: float(rules["price_off_weight"]) for d in off + idle}, info


def excluded(rules, sku, day):
    return day_weight(rules, sku, day) <= 0


def blocked_clusters(rules, clusters, today):
    """Кластеры, куда не возим по настройкам: {cluster_id: причина}."""
    out = {}
    for name in rules["skip_clusters"]:
        cl = match_cluster(name, clusters)
        if cl:
            out[cl["id"]] = "не возим (настройки → skip_clusters)"
    arrive = today + timedelta(days=int(rules["lead_time_days"]))
    lo, hi = (arrive - timedelta(days=1)).isoformat(), (arrive + timedelta(days=1)).isoformat()
    for b in rules["cluster_bans"]:
        if str(b["from"]) <= hi and str(b["to"]) >= lo:
            cl = match_cluster(b["cluster"], clusters)
            if cl:
                d = lambda x: ".".join(reversed(str(x).split("-")))  # noqa: E731
                why = f"запрет приёмки {d(b['from'])}–{d(b['to'])}" + (f": {b['reason']}" if b.get("reason") else "")
                out.setdefault(cl["id"], why)
    return out


def cluster_stock(by_cluster, clusters):
    """Остатки по дням в кластерах отгрузки: {дата: {cluster_id: шт}}."""
    cst, ids = {}, {}                           # ids — кластер каждого названия: строк тысячи, названий десятки
    for d, name, v in by_cluster or []:
        if name not in ids:
            ids[name] = (match_cluster(name, clusters) or {}).get("id")
        k = ids[name]
        if k is not None:
            x = cst.setdefault(d, {})
            x[k] = x.get(k, 0) + (v or 0)
    return cst


def demand_by_cluster(orders, daily_stock, rules, sku, today, clusters=None, by_cluster=None, day_mult=None,
                      before=None, cst=None):
    """Спрос по кластерам доставки, шт/день (взвешенно по давности), доля отмен, откуда возили.
    clusters + by_cluster (остатки по дням и кластерам) — чтобы не учитывать неполные дни кластера.
    Возвращает (спрос {кластер_доставки: шт/день}, отмены {кластер: (отменено, всего)},
    откуда {кластер_доставки: {кластер_отгрузки: шт}}, дней в расчёте, дней без наличия,
    неполные {кластер_доставки: дней не учтено}, почти без своего товара {кластер_доставки: дней без товара},
    дни в расчёте до первого снимка остатков — дефицит в них не проверен (пропущенный снимок — «нет данных», не 0),
    кластеры, где своего товара почти не было: полных дней < 7 {кластер_доставки: полных дней}).
    day_mult {дата: множитель} — вес дня по цене для покупателя; before — дни раньше этой даты не в счёт
    (товара ещё не было в продаже); cst — уже посчитанный cluster_stock(by_cluster, clusters)."""
    W = int(rules["demand_window_days"])
    hl = float(rules["half_life_days"]) or 1e9
    days = [(today - timedelta(days=i)).isoformat() for i in range(1, W + 1)]
    known = bool(daily_stock)
    use, no_stock = {}, 0
    for i, d in enumerate(days, 1):
        if before and d < before:
            continue
        k = min(day_weight(rules, sku, d), (day_mult or {}).get(d, 1.0))   # распродажа и другая цена — не перемножаются
        if k <= 0:
            continue
        if rules["in_stock_only"] and known and d in daily_stock and not (daily_stock[d] or 0) > 0:
            no_stock += 1
            continue
        use[d] = 0.5 ** (i / hl) * k
    canc, src, qd = {}, {}, {}
    for d, to, frm, cancelled, q in orders:
        q = float(q or 0)
        c = canc.setdefault(to, [0.0, 0.0])
        c[1] += q
        if cancelled:
            c[0] += q
        if frm:
            src.setdefault(to, {})
            src[to][frm] = src[to].get(frm, 0.0) + q
        if cancelled and not rules["count_cancelled"]:
            continue
        qd.setdefault(to, {})
        qd[to][d] = qd[to].get(d, 0.0) + q
    if not (clusters and by_cluster):
        cst = {}
    elif cst is None:
        cst = cluster_stock(by_cluster, clusters)
    nxt_day = {d: (date.fromisoformat(d) + timedelta(days=1)).isoformat() for d in use} if cst else {}
    thr_k = float(rules["partial_day_pct"]) / 100
    dem, partial, low_own, few = {}, {}, {}, {}
    for to, per in qd.items():
        days_to = dict(use)
        if cst and use:
            serve = serve_of(to, src, rules, clusters, [])
            own = {d: sum(x.get(k, 0) for k in serve) for d, x in cst.items()}   # свой товар по дням
            left = own.get                         # дня нет в снимках — None

            def ran_out(d):
                nxt = left(nxt_day[d])
                return nxt is not None and nxt <= 0
            # средний спрос для порога — взвешенный, по дням, когда свой товар был и не кончился за день
            full = [d for d in use if left(d) is None or (left(d) > 0 and not ran_out(d))]
            full = full or list(use)               # своего товара не было ни дня — среднее по всем дням
            ws = sum(use[d] for d in full)
            avg = sum(use[d] * per.get(d, 0.0) for d in full) / ws if ws else 0.0
            if serve and avg > 0:
                drop = [d for d in use if left(d) is not None and (left(d) < thr_k * avg or ran_out(d))]
                if drop and len(use) - len(drop) >= 7:
                    for d in drop:
                        days_to.pop(d)
                    partial[to] = len(drop)
                    if len(use) - len(drop) < max(7, len(use) // 4):
                        low_own[to] = len(drop)    # посчитано по немногим полным дням — с пометкой
                elif drop:
                    low_own[to] = len(drop)
                    few[to] = len(use) - len(drop)
        wsum = sum(days_to.values())
        if wsum > 0:
            dem[to] = sum(w * per.get(d, 0.0) for d, w in days_to.items()) / wsum
    first = min(daily_stock) if known else None
    no_snap = sorted(d for d in use if first is None or d < first)
    return dem, canc, src, len(use), no_stock, partial, low_own, no_snap, few


def serve_of(to, src, rules, clusters, warnings):
    """Из каких кластеров отгрузки обслуживается кластер доставки: {cluster_id: доля} (пусто — не понятно)."""
    m = {norm(k): v for k, v in rules["cluster_map"].items()}.get(norm(to))
    out = {}
    if m:
        tot = sum(m.values()) or 1
        for name, part in m.items():
            cl = match_cluster(name, clusters)
            if cl:
                out[cl["id"]] = out.get(cl["id"], 0.0) + part / tot
            else:
                warnings.append(f"Правило cluster_map: кластер «{name}» не найден среди кластеров Озона")
        return out
    cl = match_cluster(to, clusters) if to else None
    if cl:
        return {cl["id"]: 1.0}
    for name, q in (src.get(to) or {}).items():
        hit = match_cluster(name, clusters)
        if hit:
            out[hit["id"]] = out.get(hit["id"], 0.0) + q
    tot = sum(out.values())
    return {k: v / tot for k, v in out.items()} if tot else {}


def to_supply(dem, src, rules, clusters, warnings):
    """Спрос по кластерам доставки → по кластерам отгрузки {cluster_id: шт/день}."""
    out = {}
    names = {c["id"]: c["name"] for c in clusters}
    direct = {norm(k) for k in rules["cluster_map"]}
    for to, v in dem.items():
        if v <= 0:
            continue
        serve = serve_of(to, src, rules, clusters, warnings)
        for cid, part in serve.items():
            out[cid] = out.get(cid, 0.0) + v * part
        if not serve:
            warnings.append(f"Кластер доставки «{to or 'не указан'}» ({v:.2f} шт/день) — не понятно, откуда его "
                            f"возить; добавьте его в cluster_map")
        elif norm(to) not in direct and not (to and match_cluster(to, clusters)):
            warnings.append(f"Кластер доставки «{to or 'не указан'}» — нет в правилах, спрос отдан туда, "
                            f"откуда Озон возил: {', '.join(names[k] for k in serve)}")
    return out


def uplift_estimate(rows, clusters):
    """Оценка недобранного спроса кластера по истории: доля кластера покупателя в неделях, когда товар отгружали
    из этого же кластера, против недель, когда его там не было (везли из других). Ограничена 1,0–1,7.
    rows: (sku, дата, кластер доставки, кластер отгрузки, шт). Возвращает {имя кластера: {...}}."""
    cache = {}

    def cid(name):
        if name not in cache:
            cl = match_cluster(name, clusters) if name else None
            cache[name] = cl["id"] if cl else None
        return cache[name]

    weeks = {}
    for sku, d, to, frm, q in rows:
        q = float(q or 0)
        y, w, _ = date.fromisoformat(d).isocalendar()
        wk = weeks.setdefault((sku, y, w), {"all": 0.0, "from": {}, "to": {}})
        wk["all"] += q
        f, t = cid(frm), cid(to)
        if f:
            wk["from"][f] = wk["from"].get(f, 0.0) + q
        if t:
            wk["to"][t] = wk["to"].get(t, 0.0) + q
    names = {c["id"]: c["name"] for c in clusters}
    out = {}
    for k in {t for wk in weeks.values() for t in wk["to"]}:
        loc = [wk for wk in weeks.values() if wk["from"].get(k, 0) >= max(3, 0.05 * wk["all"])]
        rem = [wk for wk in weeks.values() if not wk["from"].get(k) and wk["all"] >= 5]
        orders = sum(wk["to"].get(k, 0) for wk in loc + rem)
        if len(loc) < 2 or len(rem) < 2 or orders < 50:
            continue
        sl = sum(wk["to"].get(k, 0) for wk in loc) / sum(wk["all"] for wk in loc)
        sr = sum(wk["to"].get(k, 0) for wk in rem) / sum(wk["all"] for wk in rem)
        est = 1.7 if sr <= 0 else min(1.7, max(1.0, sl / sr))
        out[names[k]] = {"estimate": round(est, 2), "share_local": round(sl * 100, 1),
                         "share_remote": round(sr * 100, 1), "weeks_local": len(loc), "weeks_remote": len(rem)}
    return out


def apply_rules(sup, rules, clusters, own_out=None):
    """Надбавки local_uplift (кроме no_uplift) и минимальные доли min_share.
    own_out {cluster_id: доля дней окна без своего товара в кластере}: надбавка применяется пропорционально ей —
    1 + (k − 1) × доля (когда в кластере свой товар, его эффект уже есть в измеренном спросе). Нет данных — целиком."""
    names = {c["id"]: c["name"] for c in clusters}
    no = [norm(x) for x in rules["no_uplift"]]
    up = {}
    for name, k in rules["local_uplift"].items():
        cl = match_cluster(name, clusters)
        if cl and not any(n and (n in norm(cl["name"]) or norm(cl["name"]) in n) for n in no):
            share = 1.0 if own_out is None or cl["id"] not in own_out else own_out[cl["id"]]
            up[cl["id"]] = 1 + (float(k) - 1) * share
    out = {cid: v * up.get(cid, 1.0) for cid, v in sup.items()}
    total = sum(out.values())
    for name, pct in rules["min_share"].items():
        cl = match_cluster(name, clusters)
        if cl and total > 0:
            out[cl["id"]] = max(out.get(cl["id"], 0.0), total * float(pct) / 100)
    return out, {names[k]: round(v, 3) for k, v in up.items()}


def buy_step(prod, rules):
    """Кратность закупки товара: своя (Настройки → Товары, buy_step) или purchase_step; товар «Кратно» —
    ещё и кратно этому числу (наименьшее общее кратное)."""
    bs = int(prod.get("buy_step") or 0)
    if prod.get("multiple") and prod.get("multiple") is not True:      # своё число (5) — вместе с кратностью закупки (10)
        bs = bs or int(rules["purchase_step"])
    box = unit_of(prod) if prod.get("multiple") else 0
    if bs and box:
        return bs * box // math.gcd(bs, box)
    return box or bs or int(rules["purchase_step"])


def stock_at(d, events, T):
    """Остаток к моменту T дней от начала расчёта (приход дня T уже на складе, продаж дня T ещё не было).
    events — приходы [(день, шт)], день 0 — то, что есть сейчас. Каждый день минус спрос d, остаток не меньше 0:
    пока товара нет, продажи теряются, «долга» нет."""
    s, t0 = 0.0, 0.0
    for t, q in sorted(events):
        if t > T:
            break
        s = max(0.0, s - d * (t - t0)) + q
        t0 = t
    return max(0.0, s - d * (T - t0))


def need_one(d, have, later, L):
    """Сколько довезти в кластер, чтобы товар не кончился L дней после приезда: have — запас к приезду,
    later — свои приходы после приезда [(дней после приезда, шт)]. Без поздних приходов — max(0, d × L − have);
    поздний приход закрывает нехватку только с своего дня."""
    if d <= 0:
        return 0.0
    got, need = 0.0, 0.0
    for t, q in sorted(later or []):
        if t >= L:
            break
        need = max(need, d * t - have - got)
        got += q
    return max(need, d * L - have - got, 0.0)


def cover_days(d, have, later):
    """Через сколько дней после приезда товар кончится: запас have, потом свои приходы later. d = 0 — None."""
    if d <= 0:
        return None
    s, t0 = float(have), 0.0
    for t, q in sorted(later or []):
        if s - d * (t - t0) < 0:
            break
        s -= d * (t - t0)
        s += q
        t0 = t
    return t0 + s / d


def need_for_days(sup, at_arrival, days, skip=(), later=None):
    """Сколько купить, чтобы после прихода поставки в каждом кластере было на days дней спроса (обратный «долив
    до уровня»): Σ по кластерам, куда везём, «довезти» (need_one; без поздних приходов — max(0, спрос × дни − запас))."""
    later = later or {}
    return sum(need_one(d, at_arrival.get(k, 0.0), later.get(k), days)
               for k, d in sup.items() if d > 0 and k not in skip)


def fill_level(demand, stock, qty, later=None):
    """Уровень L дней: Σ «довезти до L дней» = qty. Возвращает (L, {кластер: идеальное шт}).
    later {кластер: [(дней после приезда, шт)]} — свои приходы после приезда поставки."""
    later = later or {}
    ids = [k for k, v in demand.items() if v > 0]
    if not ids or qty <= 0:
        return 0.0, {}
    f = lambda L: sum(need_one(demand[k], stock.get(k, 0), later.get(k), L) for k in ids)  # noqa: E731
    hi = 1.0
    while f(hi) < qty:
        hi *= 2
    lo = 0.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if f(mid) < qty:
            lo = mid
        else:
            hi = mid
    ideal = {k: need_one(demand[k], stock.get(k, 0), later.get(k), hi) for k in ids}
    s = sum(ideal.values())
    if s > 0:
        ideal = {k: v * qty / s for k, v in ideal.items()}
    return hi, ideal


def round_boxes(ideal, qty, step, order, dump=None):
    """Штуки по кластерам кратно step (наибольшие остатки); неполная коробка — в dump.
    order — порядок кластеров для равных остатков."""
    step = max(1, int(step or 1))
    qty = int(qty)
    n = qty // step
    rest = qty - n * step
    units = {k: v / step for k, v in ideal.items()}
    base = {k: int(math.floor(v + 1e-9)) for k, v in units.items()}
    left = n - sum(base.values())
    rank = sorted(units, key=lambda k: (-(units[k] - base[k]), -units[k], order.index(k) if k in order else 999))
    for k in rank[:max(0, left)]:
        base[k] += 1
    out = {k: v * step for k, v in base.items() if v > 0}
    if rest:
        tgt = dump if dump in ideal or dump in out else None
        if tgt is None:
            tgt = max(ideal, key=lambda k: ideal[k]) if ideal else dump
        out[tgt] = out.get(tgt, 0) + rest
    return out


def assign_boxes(ideal, boxes, order):
    """Целые коробки закупки (список размеров) по кластерам: каждая — туда, где сейчас больше всего
    не хватает до идеала. Возвращает ({id: шт}, {id: [[коробок, шт], …]})."""
    ideal = {k: v for k, v in ideal.items() if v > 0} or ideal
    got = {k: 0 for k in ideal}
    lay = {}
    pos = {k: i for i, k in enumerate(order)}
    for q in sorted(boxes, reverse=True):
        k = max(ideal, key=lambda c: (ideal[c] - got[c], -pos.get(c, 0)))
        got[k] += q
        lay.setdefault(k, []).append(q)
    out = {k: v for k, v in got.items() if v}
    lays = {}
    for k, qs in lay.items():
        cnt = {}
        for q in qs:
            cnt[q] = cnt.get(q, 0) + 1
        lays[k] = [[n, q] for q, n in sorted(cnt.items(), reverse=True)]
    return out, lays


def allocate(prod, sup, at_arrival, rules, clusters, skip=(), later=None):
    """«Долив до уровня» и округление: штуки товара по кластерам отгрузки.
    sup — спрос {cluster_id: шт/день}, at_arrival — запас к приезду, later — свои приходы после приезда.
    Возвращает (L, send, layouts)."""
    qty = int(prod.get("qty") or 0)
    step = unit_of(prod)
    thr = float(rules["min_units_per_cluster"] or 0)
    if rules["small_cluster"] == "zero":
        thr = max(thr, step)
    dmd = {k: v for k, v in sup.items() if k not in skip}
    L, ideal = fill_level(dmd, at_arrival, qty, later)
    for _ in range(len(dmd)):
        small = [k for k, v in ideal.items() if 0 < v < thr]
        if not small or sum(1 for v in ideal.values() if v > 0) == 1:   # всё количество меньше порога — в один кластер
            break
        # по одному, с самого малого: штуки убранного достаются остальным, и те могут набрать порог. Убрать всех сразу —
        # отправить партию туда, где товара и так много, а кластеры без остатка оставить пустыми (фены 28.12.2026)
        dmd.pop(min(small, key=lambda k: (ideal[k], dmd[k], k)), None)
        L, ideal = fill_level(dmd, at_arrival, qty, later)
    if rules["small_cluster"] == "box" and step > 1:
        for k, v in list(ideal.items()):
            if 0 < v < step:
                ideal[k] = step
        s = sum(ideal.values())
        big = [k for k, v in ideal.items() if v > step]
        over = s - qty
        if over > 0 and big:
            bs = sum(ideal[k] - step for k in big)
            for k in big:
                ideal[k] -= over * (ideal[k] - step) / bs
    order = [c["id"] for c in clusters]
    dump = match_cluster(rules["rounding_dump_cluster"], clusters)
    boxes = [int(q) for n, q in (prod.get("boxes") or []) for _ in range(int(n)) if int(q) > 0]
    layouts = {}
    if boxes and sum(boxes) == qty and ideal:
        send, layouts = assign_boxes(ideal, boxes, order)
    else:
        send = round_boxes(ideal, qty, step, order, dump["id"] if dump else None) if ideal else {}
    return L, send, layouts


def _ru(d):
    return ".".join(reversed(d.split("-")))[:5]


def _spans_txt(days):
    """['2026-11-11', '2026-11-27', …, '2026-11-30'] → «11.11, 27–30.11»."""
    out, run = [], []
    for d in sorted(days):
        if run and date.fromisoformat(d) - date.fromisoformat(run[-1]) == timedelta(days=1):
            run.append(d)
            continue
        if run:
            out.append(run)
        run = [d]
    if run:
        out.append(run)
    return ", ".join(_ru(r[0]) if len(r) == 1 else
                     (f"{r[0][8:]}–{_ru(r[-1])}" if r[0][5:7] == r[-1][5:7] else f"{_ru(r[0])}–{_ru(r[-1])}")
                     for r in out)


def _num(v):
    return f"{v:g}".replace(".", ",")


def plan_sku(prod, clusters, rules, orders, daily_stock, stock_rows, today, warnings, skip=(), by_cluster=None,
             prices=None, est=None, inflows=None, undated=None, stock_state_=None, sku_last=None, shop_last=None,
             seller=None):
    """Расчёт одного товара. prod: {sku, qty, box_size, multiple, name, full_name, returns_factor}.
    skip — id кластеров, куда не везём; prices {дата: цена для покупателя}; est — оценка надбавки кластеров;
    inflows — свои заявки с датой [{cluster_id, date, qty, stage, number}] (load_inflows); undated — допущение о
    «в пути» без даты (now / never, иначе rules["undated_transit"]); stock_state_ — ok / stale / none (stock_state);
    seller {дата: цена продавца} — load_seller_prices."""
    sku, qty = str(prod["sku"]), int(prod.get("qty") or 0)
    label = prod.get("name") or sku
    # начало продаж: раньше первого заказа и первого дня с остатком товара ещё не было — эти дни не нули
    sold = sorted(d for d, *_r, q in orders if float(q or 0) > 0)
    had = sorted(d for d, v in (daily_stock or {}).items() if (v or 0) > 0)
    start = min(sold[:1] + had[:1]) if sold or had else None
    start, stub = real_start(start, sold[0] if sold else None, seller, rules)
    W = int(rules["demand_window_days"])
    first_day = (today - timedelta(days=W)).isoformat()
    before = start if start and start > first_day else None
    if before:
        warnings.append(f"{label}: в продаже с {'.'.join(reversed(before.split('-')))} — дни до этого не учитывались"
                        + (f" (стояла цена {round(stub):,} ₽)".replace(",", " ") if stub else ""))
    # цена для покупателя: не для товаров партиями (карты памяти, флешки)
    mult, pinfo = {}, None
    if prices and not is_batch_kind(prod.get("full_name") or prod.get("name") or ""):
        mult, pinfo = price_weights({d: v for d, v in prices.items() if not before or d >= before}, orders, rules,
                                    {d: v for d, v in (seller or {}).items() if not before or d >= before})
        if pinfo and pinfo.get("applied") is False:
            warnings.append(f"{label}: цена для покупателя недавно менялась на {pinfo['change_pct']:+d}% "
                            f"(сейчас {pinfo['now']:,} ₽, с такой ценой {pinfo['in_band']} дн.) — спрос по старой "
                            "цене, проверьте".replace(",", " "))
    cst = cluster_stock(by_cluster, clusters)
    dem, canc, src, ndays, no_stock, partial, low_own, no_snap, few = demand_by_cluster(
        orders, daily_stock, rules, sku, today, clusters, by_cluster, mult, before, cst)
    win = [(today - timedelta(days=i)).isoformat() for i in range(1, W + 1)]
    sales = sorted(d for d in win if (not before or d >= before) and sale_days(rules, d))
    if sales and float(rules["sale_day_weight"]) < 1:
        warnings.append(f"{label}: распродажи Озона учтены с весом {_num(float(rules['sale_day_weight']))}: "
                        + _spans_txt(sales))
    # кластер почти без своего товара (полных дней < 7): × оценка надбавки кластера или × low_own_uplift
    low_k, low_fixed = {}, set()
    own_up = {match_cluster(n, clusters)["id"] for n in rules["local_uplift"] if match_cluster(n, clusters)}
    no_up = {match_cluster(n, clusters)["id"] for n in rules["no_uplift"] if match_cluster(n, clusters)}
    for to in few:
        cl = match_cluster(to, clusters) if to else None
        if cl and cl["id"] in no_up:
            continue
        if cl and cl["id"] in own_up:            # своя надбавка из local_uplift — её и применит apply_rules
            low_k[to] = None
            continue
        e = (est or {}).get(cl["name"], {}).get("estimate") if cl else None
        k = float(e) if e else float(rules["low_own_uplift"])
        if to in dem:
            dem[to] *= k
        low_k[to] = round(k, 2)
        if cl:
            low_fixed.add(cl["id"])
    if no_snap and orders:
        first = min(daily_stock) if daily_stock else None
        warnings.append(f"{label}: {len(no_snap)} дн. из {ndays} — до первых снимков остатков"
                        + (f" (снимки с {'.'.join(reversed(first.split('-')))})" if first else " (снимков нет)")
                        + ": дефицит в эти дни не проверен, спрос в них может быть занижен")
    if not orders:
        warnings.append(f"{label}: в «Статистике Ozon» нет заказов FBO за {rules['demand_window_days']} дней")
    if partial:
        top = sorted(partial.items(), key=lambda x: -x[1])[:4]
        warnings.append(f"{label}: неполные дни (мало товара в кластере) не учитывались: "
                        + ", ".join(f"{to or 'не указан'} {n} дн." for to, n in top) + (" …" if len(partial) > 4 else ""))
    thin = {to: n for to, n in low_own.items() if to in partial}
    if thin:
        warnings.append(f"{label}: спрос посчитан по немногим дням со своим товаром: "
                        + ", ".join(f"{to or 'не указан'} — по {ndays - n} дн." for to, n in
                                    sorted(thin.items(), key=lambda x: -x[1])))
    if few:
        warnings.append(f"{label}: в кластере почти не было своего товара (полных дней меньше 7) — спрос умножен "
                        "на надбавку: " + ", ".join(
                            f"{to or 'не указан'} × " + (_num(low_k[to]) if low_k.get(to) else "local_uplift")
                            + f" ({few[to]} полн. дн.)" for to in sorted(few, key=lambda x: few[x]) if to in low_k))
    if no_stock:
        warnings.append(f"{label}: {no_stock} дн. товара не было в наличии — эти дни не учитывались")
    tot_c = sum(t for _, t in canc.values())
    if tot_c:
        avg_c = 100 * sum(c for c, _ in canc.values()) / tot_c
        for to, (c, t) in sorted(canc.items(), key=lambda x: -x[1][1]):
            if t >= float(rules["cancel_warn_min_orders"]) and 100 * c / t - avg_c >= float(rules["cancel_warn_pp"]):
                warnings.append(f"{label}: в кластере «{to or 'не указан'}» отмен {100 * c / t:.0f}% из {t:.0f} шт — "
                                f"больше среднего по товару ({avg_c:.0f}%)")
    sup = to_supply(dem, src, rules, clusters, warnings)
    snap_days = [d for d in ((today - timedelta(days=i)).isoformat() for i in range(1, W + 1)) if d in cst]
    own_out = {c["id"]: sum(1 for d in snap_days if cst[d].get(c["id"], 0) <= 0) / len(snap_days)
               for c in clusters} if snap_days else None
    if low_fixed:                               # надбавка за «почти без своего товара» уже учтена — не второй раз
        own_out = dict(own_out or {c["id"]: 1.0 for c in clusters}, **{k: 0.0 for k in low_fixed})
    sup, uplift = apply_rules(sup, rules, clusters, own_out)
    names = {c["id"]: c["name"] for c in clusters}
    stock, ozon = {}, {}
    unk_stock = []
    tot_now = tot_way = 0                       # весь остаток товара на Озоне (и в кластерах не из списка) — подпись в шаге 1
    for name, avail, valid, req, tr, repl, ads, ret in stock_rows:
        cl = match_cluster(name, clusters)
        s = (avail or 0) + (valid or 0 if rules["stock_include_valid"] else 0) + (req or 0) + (tr or 0) + (repl or 0)
        tot_now += (avail or 0) + ((valid or 0) if rules["stock_include_valid"] else 0)
        tot_way += (req or 0) + (tr or 0) + (repl or 0)
        if not cl:
            if s:
                unk_stock.append(f"{name} ({s} шт)")
            continue
        st = stock.setdefault(cl["id"], {"now": 0, "way": 0, "ret": 0})
        st["now"] += (avail or 0) + ((valid or 0) if rules["stock_include_valid"] else 0)
        st["way"] += (req or 0) + (tr or 0) + (repl or 0)
        st["ret"] += ret or 0
        if ads:
            ozon[cl["id"]] = ozon.get(cl["id"], 0) + float(ads)
    if unk_stock:
        warnings.append(f"{label}: остатки в кластерах, которых нет в списке Озона для поставок: {', '.join(unk_stock)}")
    # остаток известен? ok — есть в последнем снимке магазина; stale / none — нет (считаем 0, но с пометкой)
    state = stock_state_ if stock_state_ else ("ok" if stock_rows else "none")
    known = state == "ok"
    if not known:                               # старые цифры снимка не берём: остаток сейчас не известен
        stock = {}
    seen = set(stock)                           # кластеры со строкой в снимке; без строки при снимке SKU — 0
    lead = float(rules["lead_time_days"])
    rf, rf_src = returns_share(prod, rules)
    mode = undated or rules["undated_transit"]
    # «в пути» по датам: свои заявки с таймслотом — в свой день; остальное — по допущению mode
    T = lead
    dated, over = {}, []
    for x in inflows or []:
        k = str(x["cluster_id"])
        if k not in names or not x.get("qty"):
            continue
        if x.get("date"):
            t = (date.fromisoformat(x["date"][:10]) - today).days
            dated.setdefault(k, []).append([max(0, t), int(x["qty"]), x])
    for k, lst in dated.items():
        lst.sort(key=lambda y: y[0])
        st = stock.setdefault(k, {"now": 0, "way": 0, "ret": 0})
        if known:                               # снимок знает всё «в пути»: свои заявки — его часть, не сверх
            tot = sum(q for _, q, _ in lst)
            cut = tot - st["way"]
            if cut > 0:
                over.append(f"{names[k]}: по заявкам {tot} шт, в снимке в пути {st['way']}")
                for y in lst:                   # раньше всех — уже, видимо, приняты: убираем их первыми
                    t_ = min(cut, y[1])
                    y[1] -= t_
                    cut -= t_
        else:
            st["way"] += sum(q for _, q, _ in lst)
    if over:
        warnings.append(f"{label}: своих заявок с датой больше, чем «в пути» в снимке остатков — учтено не больше "
                        "снимка (ранние, видимо, уже приняты): " + "; ".join(over))
    overdue = sorted({names[k] for k, lst in dated.items() for t, q, x in lst
                      if q and x["date"][:10] < today.isoformat()})
    if overdue:
        warnings.append(f"{label}: заявка опаздывает (дата прихода прошла, не принята) — считаем, что доступна сразу: "
                        + ", ".join(overdue))
    plan_in = {}
    for k, st in stock.items():
        lst = [(t, q) for t, q, _ in dated.get(k, []) if q > 0]
        st["dated"] = sum(q for _, q in lst)
        st["undated"] = max(0, st["way"] - st["dated"])
        st["in"] = [{"date": x["date"][:10], "qty": q, "stage": x.get("stage") or "", "number": x.get("number") or ""}
                    for t, q, x in dated.get(k, []) if q > 0]
        plan_in[k] = lst

    def model(m):
        """Запас к приезду и поздние приходы при допущении m о «в пути» без даты."""
        arr, later = {}, {}
        for k, st in stock.items():
            ev = [(0, st["now"] + st["ret"] * rf + (st["undated"] if m == "now" else 0))] + plan_in.get(k, [])
            arr[k] = stock_at(sup.get(k, 0), ev, T)
            lt = [(t - T, q) for t, q in plan_in.get(k, []) if t > T]
            if lt:
                later[k] = lt
        return arr, later

    at_arrival, later = model(mode)
    undated_total = sum(st["undated"] for st in stock.values())
    total_dem = sum(sup.values())
    ozon_total = sum(ozon.values())
    if total_dem and ozon_total and abs(total_dem - ozon_total) / max(total_dem, ozon_total) > 0.3:
        warnings.append(f"{label}: спрос по заказам {total_dem:.1f} шт/день, а по данным Озона "
                        f"(среднесуточные за 28 дней) {ozon_total:.1f} — расходятся больше чем на 30%")
    days = float(prod.get("days") or 0)
    calc, alt = None, None
    step = buy_step(prod, rules)
    buy = lambda n: int(math.ceil(n / step - 1e-9)) * step if n > 0 else 0  # noqa: E731
    if not qty and days > 0:                    # «Закуплено» пусто — сколько купить на days дней
        need = need_for_days(sup, at_arrival, days, skip, later)
        qty = buy(need)
        calc = {"days": days, "need": round(need), "step": step}
        prod = dict(prod, qty=qty, boxes=None)
        if not qty:
            warnings.append(f"{label}: на {days:g} дн. хватает того, что уже на Озоне и в пути — закупать не нужно")
        if undated_total:                       # другое допущение о «в пути» без даты — для сравнения
            a2, l2 = model("never" if mode == "now" else "now")
            n2 = need_for_days(sup, a2, days, skip, l2)
            alt = {"mode": "never" if mode == "now" else "now", "need": round(n2), "qty": buy(n2)}
    L, send, layouts = allocate(prod, sup, at_arrival, rules, clusters, skip, later)
    if qty and not send:
        warnings.append(f"{label}: спроса нет ни в одном кластере — распределить {qty} шт не из чего")
    if qty and send and sum(send.values()) != qty:
        warnings.append(f"{label}: распределено {sum(send.values())} шт из {qty}")
    if not known:
        warnings.append(f"{label}: остаток неизвестен — "
                        + (f"в последнем снимке остатков магазина ({_ru(shop_last)}) товара нет, последний снимок "
                           f"товара {_ru(sku_last)}" if state == "stale" and sku_last and shop_last
                           else "снимков остатков товара нет")
                        + ": раскладка посчитана так, будто на Озоне 0 (учтены только свои заявки с датой)")
    rows = {}
    for k in set(sup) | set(stock) | set(send):
        d = sup.get(k, 0.0)
        st = stock.get(k, {"now": 0, "way": 0, "ret": 0, "dated": 0, "undated": 0, "in": []})
        after = at_arrival.get(k, 0.0) + send.get(k, 0)
        have = st["now"] + st["dated"] + (st["undated"] if mode == "now" else 0) + st["ret"] * rf + send.get(k, 0)
        cov = cover_days(d, after, later.get(k))
        rows[k] = {"cluster_id": k, "name": names[k], "demand": round(d, 3), "ozon": round(ozon.get(k, 0.0), 3),
                   "now": st["now"], "way": st["way"], "ret": st["ret"], "arrival": round(at_arrival.get(k, 0.0), 1),
                   "dated": st["dated"], "undated": st["undated"], "inflows": st["in"],
                   "stock": "unknown" if not known else ("snap" if k in seen else "absent"),
                   "send": send.get(k, 0),
                   "days_after": round(cov, 1) if cov is not None else None,
                   "days_total": round(have / d, 1) if d > 0 else None, "skip": k in skip}
    cancel = {to: round(100 * c / t, 1) for to, (c, t) in canc.items() if t >= 5}
    return {"sku": sku, "qty": qty, "calc": calc, "send": send, "layouts": layouts, "rows": rows,
            "level_days": round(L, 1), "days_used": ndays,
            "uplift": uplift, "cancel_pct": cancel, "partial_days": partial, "low_own": low_own,
            "low_own_k": low_k, "price": pinfo, "sales": sales, "start": before, "returns_factor": rf,
            "no_snap_days": len(no_snap), "no_snap_span": [no_snap[0], no_snap[-1]] if no_snap else None,
            "returns_src": rf_src, "sold": bool(sold), "stock_state": state, "stock_known": known, "sku_last": sku_last,
            "stock_now": tot_now if known else None, "stock_way": tot_way if known else None,
            "undated_mode": mode, "undated_total": undated_total,
            "dated_total": sum(st.get("dated", 0) for st in stock.values()), "alt": alt,
            "demand_total": round(total_dem, 2),
            "ozon_total": round(ozon_total, 2)}


def plan(profile, products, clusters, rules=None, today=None, path=None, skip=None, undated=None):
    """Расчёт для формы «Новая поставка». products: [{sku, qty, box_size, multiple, name}],
    clusters: [{id, name}] — кластеры Озона для поставок; skip — id кластеров, убранных из расчёта;
    undated — допущение о «в пути» без даты прихода для этого расчёта (now / never; иначе из настроек)."""
    raw = rules if rules is not None else (profile or {}).get("calc_rules") or {}
    rules = check_rules(raw)
    if undated not in (None, "", "now", "never"):
        raise DemandError("undated: now или never")
    today = today or date.today()
    path = path or db_path(profile)
    shop, _ = pick_shop(path, profile)
    rules = shop_returns(rules, raw, shop, (profile or {}).get("name"))
    clusters = [{"id": str(c["id"]), "name": c["name"]} for c in clusters if c.get("id")]
    skip = {str(x) for x in (skip or [])}
    if not clusters:
        raise DemandError("Нет списка кластеров Озона — проверьте подключение к Озону")
    blocked = blocked_clusters(rules, clusters, today)
    since = (today - timedelta(days=int(rules["demand_window_days"]))).isoformat()
    until = (today - timedelta(days=1)).isoformat()
    warnings, out = [], []
    c = connect(path)
    try:
        use = [p for p in products if p.get("sku") and str(p["sku"]).isdigit()
               and (int(p.get("qty") or 0) or float(p.get("days") or 0) > 0)]
        PR.report(0, 1, "Читаю заказы и остатки из «Статистики Ozon»")
        long_since = (today - timedelta(days=int(rules["uplift_window_days"]))).isoformat()
        est = uplift_estimate(load_weeks(c, shop, [p["sku"] for p in use], long_since), clusters)
        has_name = "name" in _columns(c, "hist_posting_item")
        shop_last = shop_last_snapshot(c, shop, today.isoformat())
        inflows = load_inflows(c, shop, today, clusters)
        PR.report(1, 10)                     # общее чтение базы — первая десятая шкалы, дальше — по товарам
        for k, p in enumerate(use):
            PR.report(1 + 9 * k / len(use), 10, f"Товар {k + 1} из {len(use)}: {p.get('name') or p['sku']}")
            orders, daily, last, stock, by_cl = load_sku(c, shop, p["sku"], since, until, asof=today.isoformat())
            prices = load_prices(c, shop, p["sku"], since, until)
            if has_name and not p.get("full_name"):
                row = c.execute("SELECT MAX(name) FROM hist_posting_item WHERE shop = ? AND sku = ?",
                                (shop, int(p["sku"]))).fetchone()
                if row and row[0]:
                    p = dict(p, full_name=row[0])
            w = []
            state = stock_state(last, shop_last)
            res = plan_sku(p, clusters, rules, orders, daily, stock, today, w, skip | set(blocked), by_cl,
                           prices, est, inflows=(inflows or {}).get(str(p["sku"])), undated=undated or None,
                           stock_state_=state, sku_last=last, shop_last=shop_last,
                           seller=load_seller_prices(c, shop, p["sku"], since, until))
            res["stock_date"] = last
            res["warnings"] = w
            warnings += w
            out.append(res)
    except sqlite3.Error as e:
        raise DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    if not out:
        raise DemandError("Укажите товары и сколько штук отправить (шаг 1) или на сколько дней закупить")
    applied = {}
    for name, k in rules["local_uplift"].items():
        cl = match_cluster(name, clusters)
        if cl:
            applied[cl["name"]] = float(k)
    for name, e in est.items():
        e["applied"] = applied.get(name, 1.0)
    for name, k in applied.items():
        est.setdefault(name, {"estimate": None, "applied": k})
    return {"shop": shop, "window": [since, until], "rules": rules, "products": out, "skip": sorted(skip),
            "undated": undated or rules["undated_transit"], "supply_orders": inflows is not None,
            "stock_date": shop_last,
            "blocked": blocked, "uplift_estimate": est, "warnings": list(dict.fromkeys(warnings))}


OTHER_CAT = "Прочее"


def _cat_rows(c, shop):
    """{sku: категория} по dim_product + dim_category «Статистики Ozon» (тип товара Озона); нет таблиц — {}."""
    try:
        if not (_columns(c, "dim_product") >= {"sku", "type_id"} and _columns(c, "dim_category") >= {"type_id", "type_name"}):
            return {}
        rows = c.execute(
            "SELECT p.sku, MAX(t.type_name) FROM dim_product p "
            "JOIN dim_category t ON t.type_id = p.type_id "
            "WHERE p.shop = ? AND p.sku IS NOT NULL AND COALESCE(t.type_name, '') <> '' GROUP BY p.sku", (shop,))
        return {str(sku): name for sku, name in rows}
    except sqlite3.Error:
        return {}


def category_of(cats, sku, name=None):
    """Категория товара: тип Озона из базы, иначе по названию (карты памяти / флешки), иначе «Прочее»."""
    if str(sku) in cats:
        return cats[str(sku)]
    import newbatch as NB
    k = NB.kind_of(name)
    return NB.KINDS[k].capitalize() if k else OTHER_CAT


def rec_days_for(rules, cat):
    return float((rules.get("rec_days_by_cat") or {}).get(cat) or rules["rec_days"])


def categories(profile, path=None):
    """Категории магазина для «Настроек»: [{name, skus}] — по товарам из базы, больше товаров — выше."""
    path = path or db_path(profile)
    shop, _ = pick_shop(path, profile)
    c = connect(path)
    try:
        cats = _cat_rows(c, shop)
        if not cats:                    # старая «Статистика Ozon» без справочника категорий — по названиям
            try:
                rows = c.execute("SELECT sku, MAX(name) FROM hist_posting_item WHERE shop = ? GROUP BY sku", (shop,))
                cats = {str(sku): category_of({}, sku, nm) for sku, nm in rows}
            except sqlite3.Error:
                cats = {}
    finally:
        c.close()
    n = {}
    for v in cats.values():
        n[v] = n.get(v, 0) + 1
    return [{"name": k, "skus": v} for k, v in sorted(n.items(), key=lambda x: (-x[1], x[0]))]


def recommend(profile, skus, clusters, rules=None, today=None, path=None):
    """Рекомендованное количество для шага 1: по каждому SKU — сколько купить, чтобы после прихода поставки
    в каждом кластере хватило на N дней (N — rec_days_by_cat категории или rec_days), как «По спросу» на N дней.
    skus — SKU или [{sku, box_size, multiple}] из формы. Возвращает {sku: {qty, days, category, need, step, warnings}}."""
    rules = check_rules(rules if rules is not None else (profile or {}).get("calc_rules") or {})
    path = path or db_path(profile)
    shop, _ = pick_shop(path, profile)
    saved = (profile or {}).get("products") or {}
    given = {}                                  # из формы: [{sku, box_size, multiple}] или просто SKU
    for x in skus or []:
        x = x if isinstance(x, dict) else {"sku": x}
        if str(x.get("sku") or "").isdigit():
            given[str(x["sku"])] = {k: x[k] for k in ("box_size", "multiple") if x.get(k) is not None}
    skus = list(given)
    if not skus:
        return {}
    c = connect(path)
    try:
        cats = _cat_rows(c, shop)
    finally:
        c.close()
    prods, cat = [], {}
    for s in skus:
        sp = dict(saved.get(s) or {}, **given[s])
        cat[s] = category_of(cats, s, sp.get("name"))
        prods.append({"sku": s, "qty": 0, "days": rec_days_for(rules, cat[s]), "name": sp.get("short") or s,
                      "full_name": sp.get("name") or "", "box_size": sp.get("box_size"),
                      "multiple": sp.get("multiple"), "buy_step": sp.get("buy_step"),
                      "returns_factor": sp.get("returns_factor")})
    r = plan(profile, prods, clusters, rules=rules, today=today, path=path)
    out = {}
    for x in r["products"]:
        calc = x.get("calc") or {}
        out[str(x["sku"])] = {"qty": x["qty"], "days": calc.get("days"), "need": calc.get("need"),
                              "step": calc.get("step"), "category": cat.get(str(x["sku"])),
                              "stock_known": x.get("stock_known", True), "stock_date": x.get("stock_date"),
                              "stock_now": x.get("stock_now"), "stock_way": x.get("stock_way"),
                              "sold": x.get("sold", True),
                              "warnings": x.get("warnings") or []}
    return out
