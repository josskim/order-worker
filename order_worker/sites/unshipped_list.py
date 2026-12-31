from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests
from playwright.async_api import Error as PlaywrightError, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from order_worker import config
from order_worker.database_transport import connection
from order_worker.sites import (
    domeggook,
    domeggook_invoice,
    domesin_invoice,
    onchannel_invoice,
    ownerclan,
    ownerclan_invoice,
    specialoffer,
    specialoffer_invoice,
)


KST = ZoneInfo("Asia/Seoul")
OWNERCLAN_CHANNELS = {"ownerclan", "Fownerclan"}
DOMEGGOOK_CHANNELS = {"domeggook", "Fdomeggook"}
SPECIALOFFER_LOGIN_URL = "https://specialoffer.kr/bbs/login.php"
SPECIALOFFER_HOME_URL = "https://specialoffer.kr/mypage/page.php?code=seller_main"
CHANNELS = (
    ("special", "스페셜오퍼"),
    ("ownerclan", "오너클랜"),
    ("Fownerclan", "F오너클랜"),
    ("onch3", "온채널"),
    ("Fonch3", "F온채널"),
    ("domeggook", "도매꾹"),
    ("Fdomeggook", "F도매꾹"),
    ("domegod", "도매의신"),
)

LOGIN_PAGE_PATHS = {
    "ownerclan": "/vender/login.php",
    "Fownerclan": "/vender/login.php",
    "onch3": "/login/login_web.php",
    "Fonch3": "/login/login_web.php",
    "domeggook": "/ssl/member/mem_loginform.php",
    "Fdomeggook": "/ssl/member/mem_loginform.php",
    "special": "/bbs/login.php",
    "domegod": "/scm/login.html",
}

LOGIN_FORM_FIELDS = {
    "ownerclan": ('input[name="id"]', 'input[name="passwd"]'),
    "Fownerclan": ('input[name="id"]', 'input[name="passwd"]'),
    "onch3": ("#login-username, input[name='username']", "#login-password, input[name='password']"),
    "Fonch3": ("#login-username, input[name='username']", "#login-password, input[name='password']"),
    "domeggook": ("#idInput", "#pwInput"),
    "Fdomeggook": ("#idInput", "#pwInput"),
    "special": ("#login_id", "#login_pw"),
    "domegod": (
        "body > div > form > input[type=text]:nth-child(4)",
        "body > div > form > input[type=password]:nth-child(5)",
    ),
}

ORDER_HEADER = re.compile(r"주문\s*(번호|코드|no)|order\s*(id|no)", re.IGNORECASE)
ORDER_DATE_HEADER = re.compile(r"(주문|결제).*(일시|일자|일|date)|^(일자|일시|date)$", re.IGNORECASE)
STATUS_HEADER = re.compile(r"(배송|주문|진행|처리)\s*상태|상태", re.IGNORECASE)
SHIPPED_STATUS = re.compile(
    r"송장\s*(등록|입력|출력)|운송장|배송\s*(중|완료)|출고\s*(완료|완료)|발송\s*완료|취소|반품|환불|반송",
    re.IGNORECASE,
)
OWNERCLAN_PENDING = {"신규주문", "배송준비"}
OWNERCLAN_STATUS_HEADERS = {"상태", "주문상태", "처리상태", "배송상태", "진행상태", "처리단계"}
OWNERCLAN_INVOICE = re.compile(r"(?:운송장|송장)(?:번호|no)|^(?:운송장|송장)$")


def _owner_pending(record: dict[str, Any]) -> bool | None:
    """None means the channel status could not be verified."""
    statuses = []
    for header, cell in zip(record["headers"], record["cells"]):
        key = _normalized(header)
        value = "" if cell is None else str(cell).strip()
        if value and (key in {"배송일", "배송일자", "배송일시"} or OWNERCLAN_INVOICE.search(key)):
            return False
        if key in OWNERCLAN_STATUS_HEADERS:
            statuses.append(re.sub(r"\s+", "", value))
    if statuses and all(v in OWNERCLAN_PENDING for v in statuses):
        return True
    if any(re.search("취소|반품|환불|반송|배송중|완료|출고|발송", v) for v in statuses):
        return False
    return None


class ChannelLoginError(RuntimeError):
    pass


class SpecialLoginConnectTimeout(ChannelLoginError):
    """Only raised before any login submission."""


class ChannelQueryError(RuntimeError):
    pass


class PublicQueryError(ChannelQueryError):
    """Only fixed, non-sensitive messages for the channel summary."""


def _now() -> datetime:
    return datetime.now(KST)


def _shipped_date_range(reference_at: datetime) -> tuple[datetime, datetime]:
    reference_kst = reference_at.replace(tzinfo=KST) if reference_at.tzinfo is None else reference_at.astimezone(KST)
    today_start = reference_kst.replace(hour=0, minute=0, second=0, microsecond=0)
    return today_start - timedelta(days=1), today_start + timedelta(days=1)


def _format_datetime(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=KST)
    else:
        value = value.astimezone(KST)
    return value.isoformat(timespec="seconds")


def _image_url(image_file: str | None, image_type: str | None, product_code: str | None) -> str | None:
    if not image_file or not image_type or not product_code:
        return None
    if image_type == "image1":
        folder = "intra_product"
    elif image_type == "image2":
        folder = "intra_image"
    else:
        return None
    return f"https://image.prahashop.shop/{folder}/{product_code}/{image_file}"


def _load_recent_delivered_orders(start_at: datetime, end_at: datetime) -> list[dict[str, Any]]:
    sites = [site for site, _ in CHANNELS]
    if config.ORDER_WORKER_TRANSPORT == "database":
        with connection() as database:
            rows = database.execute(
                """
                SELECT
                    o.id, o.site, o.buyer, o.buyer_phone, o.order_name, o.order_option,
                    o.order_ea, o.order_num1, o.order_num2, o.gls_num, o.gls_name,
                    o.gls_date, o.order_date, p.p_num,
                    image.image_url, image.image_type
                FROM intra_orders AS o
                LEFT JOIN intra_products AS p ON p.id = o.product_id
                LEFT JOIN LATERAL (
                    SELECT image_url, image_type
                    FROM intra_product_images
                    WHERE product_id = o.product_id
                    ORDER BY
                        CASE image_type WHEN 'image1' THEN 0 WHEN 'image2' THEN 1 ELSE 2 END,
                        COALESCE(sort_order, 0), id
                    LIMIT 1
                ) AS image ON TRUE
                WHERE o.site = ANY(%s)
                  AND o.stat = '배송완료'
                  AND o.gls_date >= %s
                  AND o.gls_date < %s
                ORDER BY o.gls_date DESC NULLS LAST, o.id DESC
                """,
                (sites, start_at.astimezone(KST).replace(tzinfo=None), end_at.astimezone(KST).replace(tzinfo=None)),
            ).fetchall()
        return [dict(row) for row in rows]

    headers = {}
    if config.ORDER_WORKER_RUN_HISTORY_TOKEN:
        headers["x-order-worker-token"] = config.ORDER_WORKER_RUN_HISTORY_TOKEN
    response = requests.post(
        config.INTRANET_JOB_API_URL,
        headers=headers,
        json={
            "action": "unshipped-orders",
            "start_at": _format_datetime(start_at),
            "end_at": _format_datetime(end_at),
        },
        timeout=45,
    )
    response.raise_for_status()
    payload = response.json()
    orders = payload.get("orders") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or not payload.get("success") or not isinstance(orders, list):
        raise RuntimeError("인트라넷 주문 조회 실패")
    return orders


def _normalized(value: Any) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(value or "")).casefold()


def _has_order_key(value: str, key: str) -> bool:
    if _normalized(value) == _normalized(key):
        return True
    if not key:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])", value, re.IGNORECASE))


def _record_values(record: dict[str, Any]) -> list[str]:
    values = [str(value or "") for value in record.get("cells", [])]
    values.extend(str(value or "") for value in record.get("attributes", []))
    values.extend(str(value or "") for value in record.get("links", []))
    if not values:
        values.append(str(record.get("text") or ""))
    return [value for value in values if value]


def _matches_order(record: dict[str, Any], order: dict[str, Any], site: str | None = None) -> bool:
    values = _record_values(record)
    headers = [str(header or "") for header in record.get("headers", [])]
    order_indexes = [index for index, header in enumerate(headers) if ORDER_HEADER.search(header)]
    selected_values = [
        str(record.get("cells", [])[index] or "")
        for index in order_indexes
        if index < len(record.get("cells", []))
    ]
    if site in DOMEGGOOK_CHANNELS:
        number = str(order.get("order_num1") or order.get("order_num2") or "").strip()
        return bool(number) and any(value.strip() == number for value in selected_values)
    if not selected_values and site not in OWNERCLAN_CHANNELS:
        selected_values = values

    keys = [str(order.get("order_num1") or ""), str(order.get("order_num2") or "")]
    if site in OWNERCLAN_CHANNELS:
        if not selected_values:
            return False
        normalized_values = {_normalized(value) for value in selected_values}
        return any(_normalized(key) in normalized_values for key in filter(None, keys))

    for key in filter(None, keys):
        if any(_has_order_key(value, key) for value in selected_values):
            return True
    return False


def _record_is_unshipped(record: dict[str, Any], site: str | None = None) -> bool:
    headers = [str(header or "") for header in record.get("headers", [])]
    cells = [str(cell or "") for cell in record.get("cells", [])]
    if site in DOMEGGOOK_CHANNELS:
        for header, value in zip(headers, cells):
            if re.search(r"(운송장|송장)\s*(번호|no)", header, re.I) and re.search(r"\d{6}", value.replace("-", "")):
                return False
            if re.search(r"상태|구분|현황", header) and re.search(r"(출고|발송|배송)\s*(중|완료)|발송됨", value):
                return False
    if site in OWNERCLAN_CHANNELS:
        return _owner_pending(record) is True
    status_indexes = [index for index, header in enumerate(headers) if STATUS_HEADER.search(header)]
    status_values = [cells[index] for index in status_indexes if index < len(cells)]
    return not any(SHIPPED_STATUS.search(value) for value in status_values)


def _channel_order_date(record: dict[str, Any]) -> str | None:
    headers = [str(header or "") for header in record.get("headers", [])]
    cells = [str(cell or "") for cell in record.get("cells", [])]
    date_pattern = re.compile(
        r"(?P<year>\d{2,4})[./-](?P<month>\d{1,2})[./-](?P<day>\d{1,2})(?:\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?)?"
    )
    for index, header in enumerate(headers):
        if index >= len(cells) or not ORDER_DATE_HEADER.search(header):
            continue
        match = date_pattern.search(cells[index])
        if not match:
            continue
        year = int(match.group("year"))
        if year < 100:
            year += 2000
        try:
            date = datetime(
                year,
                int(match.group("month")),
                int(match.group("day")),
                int(match.group("hour") or 0),
                int(match.group("minute") or 0),
                int(match.group("second") or 0),
                tzinfo=KST,
            )
        except ValueError:
            continue
        return date.isoformat(timespec="seconds")
    return None


def _matched_orders(
    site: str,
    records: list[dict[str, Any]],
    orders: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    matched: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}
    site_orders = [order for order in orders if order.get("site") == site]
    if not site_orders:
        return []
    for record in records:
        if not _record_is_unshipped(record, site):
            continue
        for order in site_orders:
            if _matches_order(record, order, site):
                matched[int(order["id"])] = (order, record)
    return [matched[key] for key in sorted(matched)]


def _serialize_order(order: dict[str, Any], site_label: str) -> dict[str, Any]:
    shipped_at = order.get("gls_date") or order.get("order_date")
    product_code = str(order.get("p_num") or "")
    return {
        "id": int(order["id"]),
        "siteCode": str(order.get("site") or ""),
        "site": site_label,
        "buyer": str(order.get("buyer") or ""),
        "phone": str(order.get("buyer_phone") or ""),
        "productName": str(order.get("order_name") or ""),
        "option": str(order.get("order_option") or ""),
        "quantity": int(order.get("order_ea") or 0),
        "imageUrl": _image_url(
            str(order.get("image_url") or "") or None,
            str(order.get("image_type") or "") or None,
            product_code or None,
        ),
        "channelOrderNumber": str(order.get("order_num1") or order.get("order_num2") or ""),
        "invoiceNumber": str(order.get("gls_num") or ""),
        "carrier": str(order.get("gls_name") or ""),
        "orderDate": _format_datetime(order.get("order_date")),
        "shippedAt": _format_datetime(shipped_at),
    }


EXTRACT_ROWS_SCRIPT = """(mode) => {
  const strict = Boolean(mode);
  const text = element => (element?.innerText || element?.textContent || '').replace(/\\s+/g, ' ').trim();
  const rows = [];
  let hasOrderTable = false;
  const owner = mode === 'ownerclan' || mode === 'Fownerclan';
  const label = cell => {
    if (!owner) return text(cell);
    if (cell.querySelector('table')) return '';
    const img = cell.querySelector('img');
    return [text(cell), cell.title, cell.getAttribute('aria-label'), img?.alt, img?.title]
      .filter(Boolean).join(' ').trim();
  };
  const orderLabel = /^(주문\\s*(번호|코드|no)|order\\s*(id|no))/i;
  for (const table of Array.from(document.querySelectorAll('table'))) {
    const candidates = Array.from(table.rows);
    const headerRow = strict ? (owner ? candidates : candidates.slice(0, 6)).find(row =>
      Array.from(row.cells).some(cell => orderLabel.test(label(cell))))
      : table.querySelector('thead tr') || Array.from(table.querySelectorAll('tr')).find(row => row.querySelector('th'));
    // Legacy lists can put an order number in a detail link without a text header.
    if (owner && !headerRow && table.getClientRects().length &&
        document.querySelector('img[src*="orderexceldown"],a[href*="OrderExcel"] img')) {
      for (const row of candidates) {
        if (!row.getClientRects().length || row.cells.length < 2) continue;
        for (const a of row.querySelectorAll('a[href]')) {
          if (a.closest('tr') !== row) continue;
          const number = text(a);
          if (!/^[A-Za-z0-9-]{5,}$/.test(number) || !/[0-9]/.test(number)) continue;
          if (!URL.canParse(a.href)) continue;
          const url = new URL(a.href);
          if (url.origin !== location.origin || !/^https?:$/.test(url.protocol)) continue;
          if (![...url.searchParams].some(([k,v]) =>
              /^(order|od)_?(no|num|id|code)$/i.test(k) && v === number)) continue;
          const cells = Array.from(row.cells).map(text);
          rows.push({headers:['주문번호', ...cells.map(()=>'')], cells:[number, ...cells], text:text(row)});
          hasOrderTable = true;
        }
      }
    }
    const checkedList = mode === 'special' && table.querySelector('input[name="chk[]"]');
    if (strict && ((!headerRow && !checkedList) || !table.getClientRects().length)) continue;
    const headers = owner && headerRow ? Array.from(headerRow.cells).map(label) : headerRow ? Array.from(headerRow.querySelectorAll('th,td')).map(text) : [];
    if (headers.some(value => /주문\\s*(번호|코드|no)|order\\s*(id|no)/i.test(value))) hasOrderTable = true;
    for (const row of Array.from(table.querySelectorAll('tbody tr'))) {
      if (strict && (row.closest('table') !== table ||
          (headerRow ? row.rowIndex <= headerRow.rowIndex : !row.querySelector('input[name="chk[]"]')))) continue;
      const cells = Array.from(row.querySelectorAll(':scope > td, :scope > th')).map(text);
      if (cells.length < 2 || !text(row)) continue;
      const rect = row.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      rows.push({
        headers,
        cells,
        text: text(row),
        attributes: Array.from(row.attributes).filter(attribute => attribute.name.startsWith('data-')).map(attribute => attribute.value),
        links: Array.from(row.querySelectorAll('a')).map(anchor => anchor.href),
      });
    }
  }
  for (const row of Array.from(document.querySelectorAll('[role="row"]'))) {
    if (row.closest('table')) continue;
    const cells = Array.from(row.querySelectorAll('[role="cell"], [role="gridcell"]')).map(text);
    if (cells.length < 2 || !text(row)) continue;
    const rect = row.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) continue;
    const grid = row.closest('[role="grid"], [role="table"]');
    const headers = Array.from(grid?.querySelectorAll('[role="columnheader"]') || []).map(text);
    if (strict && !headers.some(value => /주문\\s*(번호|코드|no)|order\\s*(id|no)/i.test(value))) continue;
    if (headers.some(value => /주문\\s*(번호|코드|no)|order\\s*(id|no)/i.test(value))) hasOrderTable = true;
    rows.push({ headers, cells, text: text(row), attributes: [], links: [] });
  }
  const bodyText = text(document.body);
  const specialEmpty = mode === 'special' &&
    Array.from(document.querySelectorAll('#forderlist td[colspan]')).some(cell =>
      cell.parentElement.cells.length === 1 && cell.getClientRects().length > 0 &&
      text(cell) === '자료가 없습니다.');
  const emptyMessage = specialEmpty || (strict
    ? /(조회|검색|주문|등록|데이터)[^\\n]{0,24}(없습니다|없음|(?<!\\d)0\\s*건)/.test(document.body?.innerText || '')
    : /(조회|검색).*(없|0건)|주문.*없|데이터가 없습니다/i.test(bodyText));
  return { rows, hasOrderTable, emptyMessage };
}"""


# TUI Grid renders headers and frozen columns in separate tables.
DOMEGGOOK_ROWS = r"""() => {
  const grid = document.querySelector('#lGrid');
  if (!grid) return [];
  const labels = new Map(), rows = new Map();
  for (const h of grid.querySelectorAll('.tui-grid-header-area [data-column-name]'))
    labels.set(h.dataset.columnName, h.textContent.trim());
  for (const cell of grid.querySelectorAll('.tui-grid-body-area td[data-row-key][data-column-name]')) {
    if (!cell.getClientRects().length) continue;
    const {rowKey, columnName} = cell.dataset;
    const label = labels.get(columnName);
    if (!label) continue;
    if (!rows.has(rowKey)) rows.set(rowKey, {headers: [], cells: []});
    const row = rows.get(rowKey);
    row.headers.push(label);
    row.cells.push(cell.innerText.trim());
  }
  return [...rows.values()];
}"""


async def _domeggook_orders(page: Page) -> list[dict[str, Any]]:
    for _ in range(20):
        count = domeggook.parse_order_list_count(await page.locator("body").inner_text())
        if count == 0:
            return []
        rows = await page.evaluate(DOMEGGOOK_ROWS)
        if count and len(rows) == count and all(
            any(ORDER_HEADER.search(h) and v.strip() for h, v in zip(row["headers"], row["cells"]))
            for row in rows
        ):
            return rows
        await page.wait_for_timeout(500)
    raise PublicQueryError("발주·발송 전체 건수와 주문번호 열을 확인하지 못했습니다. 페이지 누락 가능성")


async def _extract_page(page: Page, *, mode: str = "") -> dict[str, Any]:
    combined: dict[str, Any] = {"rows": [], "hasOrderTable": False, "emptyMessage": False}
    for frame in page.frames:
        try:
            result = await frame.evaluate(EXTRACT_ROWS_SCRIPT, mode)
        except Exception:
            continue
        combined["rows"].extend(result.get("rows") or [])
        combined["hasOrderTable"] = combined["hasOrderTable"] or bool(result.get("hasOrderTable"))
        if not mode or frame == page.main_frame or result.get("hasOrderTable"):
            combined["emptyMessage"] = combined["emptyMessage"] or bool(result.get("emptyMessage"))
    return combined


async def _is_login_page(page: Page, site: str) -> bool:
    path = urlsplit(str(page.url)).path.casefold()
    if site in ownerclan_invoice.ACCOUNTS and path in {"/v2/member/loginform.php", "/v2/member/login.php"}:
        return True
    expected_login_path = LOGIN_PAGE_PATHS.get(site, "").casefold()
    if expected_login_path and path == expected_login_path:
        return True

    fields = LOGIN_FORM_FIELDS.get(site, ())
    if not fields:
        return False
    try:
        return all([await page.locator(selector).first.is_visible() for selector in fields])
    except Exception:
        return False


async def _raise_if_login_page(page: Page, site: str) -> None:
    if await _is_login_page(page, site):
        raise ChannelLoginError("로그인 화면으로 되돌아왔습니다.")


async def _goto_specialoffer_readonly(page: Page, url: str) -> None:
    await page.goto(
        url,
        wait_until="commit",
        timeout=specialoffer.NAVIGATION_TIMEOUT_MS,
    )
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightError:
        # Core pages can be usable while a third-party resource blocks DOMContentLoaded.
        pass


def _route(url):
    parsed = urlsplit(url)
    if parsed.hostname not in {"specialoffer.kr", "ownerclan.com"}:
        return "blank" if url == "about:blank" else "external"
    if parsed.path not in {"/", "/vender/login.php", "/vender/order_list.php",
                           "/bbs/login.php", "/bbs/login_check.php", "/mypage/page.php"}:
        return "other"
    code = parse_qs(parsed.query).get("code", [""])[0]
    return parsed.path + ("?" + code if code in {"seller_main", "seller_odr_2", "seller_odr_3"} else "")


def _diagnose(page, message: str) -> None:
    # Only pass structural values and allowlisted routes, never raw browser errors.
    events = getattr(page, "unshipped_diagnostics", None)
    if isinstance(events, list):
        if len(events) >= 64:
            del events[8]  # Preserve initial navigation and the most recent evidence.
        events.append(message[:1536])
    print(message, flush=True)


def _trace_documents(page, site):
    if not hasattr(page, "on"):
        return

    page.unshipped_diagnostics = []

    def log(event, request, status=""):
        if request.resource_type != "document" or not request.is_navigation_request():
            return
        try:
            if request.frame != page.main_frame:
                return
        except PlaywrightError:
            pass  # A navigation can start before its frame is available.
        _diagnose(page, f"[unshipped:{site}] {event} {_route(request.url)} "
              f"redirect={bool(request.redirected_from)} {status}")

    def failed(request):
        reason = request.failure
        log("failed", request, reason if reason in {
            "net::ERR_ABORTED", "net::ERR_CONNECTION_RESET", "net::ERR_CONNECTION_TIMED_OUT",
            "net::ERR_NAME_NOT_RESOLVED", "net::ERR_TOO_MANY_REDIRECTS",
        } else "other")

    page.on("request", lambda req: log("request", req))
    page.on("response", lambda res: log("response", res.request, res.status))
    page.on("requestfailed", failed)
    page.on("framenavigated", lambda frame: _diagnose(page,
        f"[unshipped:{site}] commit {_route(frame.url)}"
    ) if frame == page.main_frame else None)


_STRUCTURE = r"""() => {
  const labels = new Set(['주문번호','주문코드','주문No','주문일','주문일자','상품명','배송상태',
    '주문상태','송장번호','운송장번호','발송처리','주문관리','주문목록','오너클랜','스페셜오퍼',
    '배송준비','배송준비중','발송대기','배송중','결제완료','입금완료','로그인']);
  const safe = s => s.replace(/\s+/g,'').split(/[|>·-]/).filter(x => labels.has(x));
  const select = q => [...document.querySelectorAll(q)].filter(x => x.getClientRects().length);
  return {
    title: safe(document.title),
    active: select('.active,.on,[aria-selected=true],option:checked').flatMap(x=>safe(x.textContent)).slice(0,8),
    login: select('input[type=password]').length,
    excel: select('img[src*="orderexceldown"],a[href*="OrderExcel"] img').length,
    tables: select('table').length,
    rows: select('tr').length,
    headers: [...new Set(select('th,thead td,[role=columnheader],tr:first-child>td')
      .flatMap(x=>safe(x.innerText)))],
    lists: select('table').filter(t=>t.querySelector('th,thead,img[src*="orderexceldown"]'))
      .slice(0,12).map(t=>({rows:t.rows.length,columns:t.rows[0]?.cells.length||0}))
  };
}"""


async def _snapshot(page, site, stage):
    try:
        frames = page.frames
        try:
            cookie_count = len(await asyncio.wait_for(page.context.cookies([page.url]), 2))
        except Exception:
            cookie_count = "unknown"
        _diagnose(page, f"[unshipped:{site}] {stage} path={_route(page.url)} "
              f"cookies={cookie_count} frames={len(frames)}")
        for index, frame in enumerate(frames):
            try:
                parent = frames.index(frame.parent_frame) if frame.parent_frame else -1
                shape = await asyncio.wait_for(frame.evaluate(_STRUCTURE), 2)
                _diagnose(page, f"[unshipped:{site}] {stage} frame={index} parent={parent} "
                      f"path={_route(frame.url)} {shape}")
            except Exception:
                _diagnose(page, f"[unshipped:{site}] {stage} frame={index} unreadable")
    except Exception:
        _diagnose(page, f"[unshipped:{site}] {stage} snapshot unavailable")


async def _open_pending_list(page: Page, url: str, site: str) -> dict[str, Any]:
    expected = urlsplit(url)

    def on_list() -> bool:
        current = urlsplit(page.url)
        return (current[:3] == expected[:3] and
                parse_qs(current.query).get("code") == parse_qs(expected.query).get("code"))

    # Repeat only the list GET. Login submission and order actions are never retried.
    saw_table = False
    for attempt in range(2):
        try:
            response = await page.goto(url, wait_until="commit", timeout=60000 if site == "special" else 45000)
        except PlaywrightError:
            if attempt:
                raise
            continue
        await _raise_if_login_page(page, site)
        if response and not response.ok:
            if attempt:
                raise PublicQueryError(f"주문목록 문서 응답 오류 (HTTP {response.status})")
            continue
        empty_count = 0
        for _ in range(30):
            await _raise_if_login_page(page, site)
            if on_list():
                result = await _extract_page(page, mode=site)
                saw_table |= bool(result["hasOrderTable"])
                if result["rows"]:
                    return result
                empty_count = empty_count + 1 if result["emptyMessage"] else 0
                if empty_count >= 3:
                    return result
            else:
                empty_count = 0
            await page.wait_for_timeout(500)
    await _raise_if_login_page(page, site)
    if not on_list():
        raise PublicQueryError("주문목록 이동 후 예상 경로와 다름")
    return {"rows": [], "hasOrderTable": saw_table, "emptyMessage": False}


async def _open(page: Page, url: str, site: str) -> dict[str, Any]:
    if site in OWNERCLAN_CHANNELS or site == "special":
        return await _open_pending_list(page, url, site)
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await _raise_if_login_page(page, site)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.wait_for_timeout(700)
    await _raise_if_login_page(page, site)
    return await _extract_page(page)


def _owner_export_rows(path):
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book.worksheets[0].iter_rows(values_only=True)
        header = next(rows, ())
        expected = {16: "주문번호", 20: "배송일", 24: "주문순번", 26: "송장번호"}
        if any(i >= len(header) or _normalized(header[i]) != value for i, value in expected.items()):
            raise ValueError("unexpected export schema")
        records = []
        unknown = 0
        status_indexes = [i for i, h in enumerate(header) if _normalized(h) in OWNERCLAN_STATUS_HEADERS]
        for row in rows:
            if not any(row):
                continue
            if not row[16] or not str(row[16]).strip():
                raise ValueError("missing order number")
            decision = _owner_pending({"headers": header, "cells": row})
            if decision is None:
                unknown += 1
            elif decision:
                records.append({
                    "headers": ["주문번호", "주문번호", *[header[i] for i in status_indexes]],
                    "cells": [str(row[i] or "").strip() for i in (16, 24, *status_indexes)],
                })
        return records, unknown
    finally:
        book.close()


async def _owner_export(page, site):
    # Reuse only the collector's button lookup. Never save or upload the file.
    try:
        frame, button = await ownerclan.find_download_button(page, timeout_seconds=5)
        if urlsplit(frame.url)[:3] != urlsplit("https://ownerclan.com/vender/order_list.php")[:3]:
            raise ValueError("unexpected frame")
        async with page.expect_download(timeout=30000) as pending:
            await button.click(timeout=10000)
        download = await pending.value
        try:
            with (await download.path()).open("rb") as stream:
                records, unknown = _owner_export_rows(stream)
        finally:
            await download.delete()
    except Exception:
        raise PublicQueryError("주문목록 표 및 엑셀 확인 실패") from None
    _diagnose(page, f"[unshipped:{site}] export pending={len(records)} 상태 확인 불가={unknown}")
    return records


async def _open_specialoffer_login(page: Page, *, deferred: bool = False) -> None:
    # Only retry the public GET. Keep the browser session for the single login submission.
    try:
        if deferred:
            await specialoffer.goto_with_retry(page, SPECIALOFFER_LOGIN_URL, attempts=1)
        else:
            await specialoffer.goto_with_retry(page, SPECIALOFFER_LOGIN_URL)
    except PlaywrightTimeoutError:
        _diagnose(page, f"[unshipped:special] shared-timeout path={_route(page.url)}")
        if urlsplit(page.url)._replace(query="", fragment="").geturl() != SPECIALOFFER_LOGIN_URL:
            try:
                await page.wait_for_url(SPECIALOFFER_LOGIN_URL, wait_until="commit", timeout=5000)
            except PlaywrightError:
                raise SpecialLoginConnectTimeout("로그인 페이지 이동 실패 (TimeoutError) · 로그인 경로 진입 미확인") from None
    except Exception as exc:
        if isinstance(exc, PlaywrightError) and "ERR_CONNECTION_TIMED_OUT" in str(exc):
            raise SpecialLoginConnectTimeout("로그인 전 GET 연결 시간 초과 (ERR_CONNECTION_TIMED_OUT)") from None
        raise ChannelLoginError(f"로그인 페이지 이동 실패 ({type(exc).__name__})") from None

    if urlsplit(page.url)._replace(query="", fragment="").geturl() != SPECIALOFFER_LOGIN_URL:
        raise ChannelLoginError("로그인 페이지 이동 실패 (예상 경로와 다름)")

    try:
        for selector in ("#login_id", "#login_pw", "#login_fld > dl > dd:nth-child(5) > button"):
            await page.locator(selector).wait_for(state="visible", timeout=20000)
    except Exception:
        raise ChannelLoginError("로그인 화면을 확인하지 못했습니다.") from None


async def _login_specialoffer_readonly(page: Page, *, deferred: bool = False) -> None:
    await _open_specialoffer_login(page, deferred=deferred)
    try:
        await page.fill("#login_id", specialoffer_invoice.USER_ID)
        await page.fill("#login_pw", specialoffer_invoice.PASSWORD)
        await page.click("#login_fld > dl > dd:nth-child(5) > button", no_wait_after=True)
    except Exception:
        raise ChannelLoginError("로그인 양식 처리 실패") from None

    try:
        await page.wait_for_url(
            lambda url: "/bbs/login.php" not in url,
            wait_until="commit",
            timeout=30000,
        )
    except PlaywrightError:
        # The session may already be set even if the login URL is still visible.
        # Confirm it on the protected page instead of submitting credentials again.
        pass

    try:
        await _goto_specialoffer_readonly(page, SPECIALOFFER_HOME_URL)
    except Exception:
        raise ChannelLoginError("로그인 후 첫 페이지 이동 실패") from None
    if await _is_login_page(page, "special"):
        raise ChannelLoginError("로그인 후 페이지 이동 · 보호된 페이지가 로그인 화면으로 돌아왔습니다.")
    await specialoffer_invoice.close_popup(page)


async def _login(page: Page, site: str) -> None:
    try:
        if site in ownerclan_invoice.ACCOUNTS:
            user_id, password, label = ownerclan_invoice.ACCOUNTS[site]
            try:
                await ownerclan_invoice.login(page, user_id, password, label)
            except PlaywrightTimeoutError:
                raise ChannelLoginError("로그인 페이지 또는 제출 후 응답 대기 시간 초과") from None
            except PlaywrightError:
                raise ChannelLoginError("로그인 페이지 이동 또는 양식 처리 실패") from None
        elif site in onchannel_invoice.ACCOUNTS:
            user_id, password, label = onchannel_invoice.ACCOUNTS[site]
            await onchannel_invoice.login(page, user_id, password, label)
        elif site in domeggook_invoice.ACCOUNTS:
            user_id, password, label = domeggook_invoice.ACCOUNTS[site]
            await domeggook_invoice.login(page, user_id, password, label, validate_login_url=False)
        elif site == "special":
            # Match the collection worker's authenticated landing-page flow
            # without running its order-state-changing actions.
            await _login_specialoffer_readonly(page)
        elif site == "domegod":
            await domesin_invoice.login(page)
        else:
            raise ChannelLoginError("로그인 설정을 찾지 못했습니다.")
    except ChannelLoginError:
        raise
    except Exception:
        raise ChannelLoginError("로그인 실패") from None

    # Some channels keep the login URL after accepting the session. Verify the
    # session only after navigating to a protected order page.


async def _query_site(page: Page, site: str) -> tuple[list[dict[str, Any]], bool]:
    results: list[dict[str, Any]] = []
    routes: list[str] = []
    if site in ownerclan_invoice.ACCOUNTS:
        routes = ["https://ownerclan.com/vender/order_list.php"]
    elif site in onchannel_invoice.ACCOUNTS:
        routes = [
            "https://www.onch3.co.kr/supplier/orders.php",
            "https://www.onch3.co.kr/supplier/orders.php?state=preparing",
        ]
    elif site in domeggook_invoice.ACCOUNTS:
        try:
            await page.locator("#rightMenu > li:nth-child(6) > a").click(timeout=12000)
            await page.wait_for_load_state("domcontentloaded", timeout=20000)
            await _raise_if_login_page(page, site)
            await page.locator("#orderStatusZone > div.pContent > div.halfZone.pLeft > ul > li:nth-child(2)").click(timeout=12000)
            await page.wait_for_load_state("domcontentloaded", timeout=20000)
            await _raise_if_login_page(page, site)
            await page.wait_for_timeout(700)
            return await _domeggook_orders(page), False
        except ChannelQueryError:
            raise
        except Exception:
            if await _is_login_page(page, site):
                raise ChannelLoginError("로그인 화면으로 되돌아왔습니다.") from None
            raise ChannelQueryError("조회 실패") from None
    elif site == "special":
        routes = [
            "https://specialoffer.kr/mypage/page.php?code=seller_odr_2",
            "https://specialoffer.kr/mypage/page.php?code=seller_odr_3",
        ]
    elif site == "domegod":
        routes = [
            "https://www.domesin.com/scm/M_order/list.html",
            "https://www.domesin.com/scm/M_order/list.html?o_status=1",
        ]

    succeeded_routes = 0
    failed_routes = 0
    for route in routes:
        try:
            result = await _open(page, route, site)
            if site in OWNERCLAN_CHANNELS or site == "special":
                _diagnose(page, f"[unshipped:{site}] list={_route(route)} table={result['hasOrderTable']} "
                      f"records={len(result['rows'])} empty={result['emptyMessage']}")
            if site in OWNERCLAN_CHANNELS and not result["emptyMessage"]:
                if not result["hasOrderTable"]:
                    results.extend(await _owner_export(page, site))
                    succeeded_routes += 1
                    continue
                if not result["rows"]:
                    raise PublicQueryError("주문번호 열 확인 · 데이터 행과 빈 목록 안내 없음")
            if not result["rows"] and not result["emptyMessage"]:
                failed_routes += 1
                continue
            succeeded_routes += 1
            if site in OWNERCLAN_CHANNELS:
                unknown = sum(_owner_pending(row) is None for row in result["rows"])
                _diagnose(page, f"[unshipped:{site}] screen 상태 확인 불가={unknown}")
            results.extend(result["rows"])
        except (ChannelLoginError, ChannelQueryError):
            raise
        except PlaywrightTimeoutError:
            if site in OWNERCLAN_CHANNELS:
                raise PublicQueryError("주문목록 페이지 응답 대기 시간 초과") from None
            failed_routes += 1
        except Exception:
            if site in OWNERCLAN_CHANNELS:
                raise PublicQueryError("주문목록 페이지 이동 또는 표 읽기 실패") from None
            failed_routes += 1
    if succeeded_routes == 0:
        raise PublicQueryError("주문목록 행과 빈 목록 안내를 확인하지 못했습니다.")

    deduplicated: dict[tuple[str, ...], dict[str, Any]] = {}
    for record in results:
        key = tuple(_normalized(value) for value in record.get("cells", []))
        if key and any(key):
            deduplicated[key] = record
    # The second return value identifies a partial page failure so the UI does
    # not report a channel as fully checked when one pending-order view failed.
    return list(deduplicated.values()), failed_routes > 0


def _make_item(order: dict[str, Any], label: str, record: dict[str, Any]) -> dict[str, Any]:
    item = _serialize_order(order, label)
    item["orderDate"] = _channel_order_date(record) or item["orderDate"]
    return item


async def run(on_progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    checked_at = _now()
    start_at, end_at = _shipped_date_range(checked_at)
    shipment_period = {
        "shippedDateFrom": start_at.date().isoformat(),
        "shippedDateTo": (end_at - timedelta(days=1)).date().isoformat(),
    }
    intranet_query_error = None
    try:
        internal_orders = _load_recent_delivered_orders(start_at, end_at)
    except Exception:
        internal_orders = []
        intranet_query_error = "인트라넷 주문 조회 실패"
    channel_results: list[dict[str, Any]] = []
    result_items: dict[int, dict[str, Any]] = {}

    results_by_site: dict[str, dict[str, Any]] = {}

    def publish(current_site: str | None) -> None:
        channel_results[:] = [results_by_site[site] for site, _ in CHANNELS if site in results_by_site]
        if on_progress:
            try:
                on_progress({
                    "checkedAt": _now().isoformat(timespec="seconds"),
                    **shipment_period,
                    "summary": list(channel_results),
                    "items": list(result_items.values()),
                    "intranetQuerySuccess": intranet_query_error is None,
                    "intranetQueryError": intranet_query_error,
                    "currentSite": current_site,
                })
            except Exception:
                pass

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=config.HEADLESS)

        async def check_channel(site: str, label: str, deferred: bool = False):
            retry = False
            items: dict[int, dict[str, Any]] = {}
            channel_result: dict[str, Any] = {
                "siteCode": site,
                "site": label,
                "success": False,
                "orderCount": 0,
            }
            try:
                context = await browser.new_context(accept_downloads=site in OWNERCLAN_CHANNELS or site == "special")
                try:
                    page = await context.new_page()
                    if site == "special":
                        page.set_default_navigation_timeout(specialoffer.NAVIGATION_TIMEOUT_MS)
                    elif site in OWNERCLAN_CHANNELS:
                        page.set_default_timeout(30000)
                    else:
                        page.set_default_timeout(15000)
                    try:
                        try:
                            if site in OWNERCLAN_CHANNELS or site == "special":
                                _trace_documents(page, site)
                                channel_result["diagnostics"] = getattr(page, "unshipped_diagnostics", [])
                            if deferred:
                                await _login_specialoffer_readonly(page, deferred=True)
                            else:
                                await _login(page, site)
                            if site in OWNERCLAN_CHANNELS or site == "special":
                                await _snapshot(page, site, "after-login")
                            if site == "special":
                                page.set_default_timeout(15000)
                        except ChannelLoginError as exc:
                            if site == "special" and not deferred and isinstance(exc, SpecialLoginConnectTimeout):
                                retry = True
                            channel_result["error"] = str(exc) or "로그인 실패"
                        except Exception:
                            channel_result["error"] = "로그인 실패"
                        else:
                            try:
                                records, partially_failed = await _query_site(page, site)
                                channel_result["success"] = not partially_failed
                                if partially_failed:
                                    channel_result["error"] = "일부 주문 상태 조회 실패"
                                channel_result["orderCount"] = len(records)
                                if channel_result["success"] or records:
                                    for order, record in _matched_orders(site, records, internal_orders):
                                        items[int(order["id"])] = _make_item(order, label, record)
                            except (ChannelLoginError, PublicQueryError) as exc:
                                channel_result["error"] = str(exc) or "로그인 실패"
                            except Exception:
                                channel_result["error"] = "조회 실패"
                    finally:
                        if site in OWNERCLAN_CHANNELS or site == "special":
                            await _snapshot(page, site, "final")
                finally:
                    await context.close()
            except Exception:
                channel_result["error"] = "조회 실패"

            return site, channel_result, items, retry

        concurrency = asyncio.Semaphore(3)

        async def check_bounded(site: str, label: str):
            async with concurrency:
                return await check_channel(site, label)

        tasks = [asyncio.create_task(check_bounded(site, label)) for site, label in CHANNELS]
        try:
            retry_special = False
            for task in asyncio.as_completed(tasks):
                site, channel_result, items, retry = await task
                results_by_site[site] = channel_result
                result_items.update(items)
                retry_special |= retry
                next_site = next((label for code, label in CHANNELS if code not in results_by_site), None)
                publish(next_site or (dict(CHANNELS)["special"] if retry_special else None))
            if retry_special:
                site, channel_result, items, _ = await check_channel("special", dict(CHANNELS)["special"], deferred=True)
                channel_result["deferredRetry"] = True
                results_by_site[site] = channel_result
                result_items.update(items)
                publish(None)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await browser.close()

    success_count = sum(1 for result in channel_results if result["success"])
    status = "succeeded" if success_count == len(CHANNELS) and intranet_query_error is None else "partial" if success_count else "failed"
    return {
        "checkedAt": _now().isoformat(timespec="seconds"),
        **shipment_period,
        "summary": channel_results,
        "items": list(result_items.values()),
        "intranetQuerySuccess": intranet_query_error is None,
        "intranetQueryError": intranet_query_error,
        "status": status,
    }
