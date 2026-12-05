import re
from math import ceil
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from flask import Response, flash, redirect, render_template, request, send_file, session, url_for
from pymongo import DESCENDING

from models import STATUS, now

from ..audit import (
    insert_audit_logs,
    make_change_detail,
    make_change_status,
    push_item_audits,
)
from ..constants import (
    BRAND_OPTIONS,
    OWNERSHIP_ADMIN,
    SELLABLE_STATUSES,
    STATUS_ZH,
    VALID_OWNERSHIPS,
)
from ..item_creation import create_item_from_form
from ..utils import (
    datetimes_same_instant,
    find_date_yyyy_mm_dd_in_text,
    format_datetime_local,
    is_object_id,
    money_int,
    parse_datetime_local_to_utc,
)
from consignment_receipt_template.consignment_agreement_generation import (
    generate_consignment_agreement_docx_bytes,
)
from consignment_receipt_template.consignment_settlement_generation import (
    generate_consignment_settlement_docx_bytes,
)
from receipt_template.receipt_generation import generate_receipt_docx_bytes
from .sales import _sync_sold_to_shopify
from ..auth import ROLE_ADMIN
from ..inventory_scan_history import scan_history_for_skus, scanned_in_both
from ..url_redirects import WEBSITE_LABELS, website_snapshot
from ..claude_analytics import norm_ccy
from .. import shopify_maintenance



# ---------------- 库存列表排序（只读，不改数据） ----------------
# ""           录入系统时间 新→旧（默认，和以前一样）
# "date_desc"  收货/寄卖日期 新→旧；"date_asc" 旧→新
# "cost_desc"  成本 高→低；"cost_asc" 低→高
LIST_SORTS = ("", "date_desc", "date_asc", "cost_desc", "cost_asc")
# Rough rates (same defaults as Claude新增分析), only used to put
# mixed-currency costs in a sensible order. Unknown currency → sorted last.
SORT_TO_SGD = {"SGD": 1.0, "RMB": 1 / 5.3, "USD": 1.3}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _aware(value):
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _shown_date(doc):
    """The date the list shows in 收货/寄卖日期."""
    return _aware(doc.get("purchase_at")) or _aware(doc.get("created_at"))


def _cost_in_sgd(doc):
    try:
        cost = float(doc.get("cost"))
    except (TypeError, ValueError):
        return None
    if cost <= 0:
        return None
    currency = norm_ccy(doc.get("cost_currency") or doc.get("currency") or "SGD")
    if currency is None:
        return None
    return cost * SORT_TO_SGD[currency]


# ---------------- 网站状态筛选（来自每小时的 Shopify 全量扫描，只在内存里） ----------------
WEB_FILTERS = {
    "any": "在网站上（任何状态）",
    "selling": "网站在售（上架且有库存）",
    "zero": "网站上架但库存为 0",
    "draft": "网站草稿",
    "archived": "网站已归档",
    "none": "不在网站上（Shopify 没有这个 SKU，只看 7 位 SKU）",
}


# ---------------- 状态筛选：已到货/上架 但未出现在最近一次盘库 ----------------
NOT_IN_LAST_CHECK = "NOT_IN_LAST_CHECK"
NOT_IN_LAST_CHECK_STATUSES = ("RECEIVED", "ON_SHELF")


def _latest_checks(inventory_check_sessions):
    """The checks 最近一次盘库 is compared against (read-only).

    A bag is either on display or in the back room, so this takes both kinds:
    for each kind, the latest finished check plus the latest check still in
    progress (bags already scanned there are not missing either).
    """
    fields = {"check_type": 1, "status": 1, "started_at": 1, "completed_at": 1,
              "scanned_skus": 1, "scans": 1}
    latest = []
    for check_type in ("store", "room"):
        for status, order in (("completed", "completed_at"), ("active", "started_at")):
            doc = inventory_check_sessions.find_one(
                {"status": status, "check_type": check_type}, fields,
                sort=[(order, DESCENDING)],
            )
            if doc:
                latest.append(doc)
    return latest


def _sorted_page(items, filt, sort, skip, limit):
    """One page of the item list in the chosen order.

    Default: newest entered first, straight from MongoDB (as before). Other
    orders read only the sort fields of the matching items, order them here,
    then load the full documents for this page. Nothing is written or stored.
    """
    if not sort:
        return list(items.find(filt).sort("created_at", DESCENDING).skip(skip).limit(limit))
    keys = list(items.find(filt, {
        "_id": 1, "purchase_at": 1, "created_at": 1,
        "cost": 1, "cost_currency": 1, "currency": 1,
    }))

    def newest_first(doc):
        return (_shown_date(doc) or _EPOCH, _aware(doc.get("created_at")) or _EPOCH)

    if sort == "date_asc":
        keys.sort(key=newest_first)
    elif sort in ("cost_desc", "cost_asc"):
        keys.sort(key=newest_first, reverse=True)   # ties: newest first
        priced = [k for k in keys if _cost_in_sgd(k) is not None]
        unpriced = [k for k in keys if _cost_in_sgd(k) is None]
        priced.sort(key=_cost_in_sgd, reverse=(sort == "cost_desc"))
        keys = priced + unpriced                    # no cost: always last
    else:   # date_desc
        keys.sort(key=newest_first, reverse=True)

    page_ids = [k["_id"] for k in keys[skip:skip + limit]]
    if not page_ids:
        return []
    by_id = {doc["_id"]: doc for doc in items.find({"_id": {"$in": page_ids}})}
    return [by_id[i] for i in page_ids if i in by_id]

def register(app, items, audit_logs=None, inventory_check_sessions=None):
    app.jinja_env.globals.setdefault("shopify_admin_url", shopify_maintenance.admin_product_url)
    def _dt8_date_str(value) -> str:
        """
        Format a datetime (aware/naive/iso str) as YYYY-MM-DD in UTC+8.
        """
        from datetime import datetime

        if value is None or value == "":
            return ""
        dt = None
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except Exception:
                return value
        else:
            return str(value)

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt8_tz = timezone(timedelta(hours=8))
        return dt.astimezone(dt8_tz).strftime("%Y-%m-%d")

    def _fmt_money(ccy: str, amount) -> str:
        try:
            amt = int(amount or 0)
        except Exception:
            amt = 0
        c = (ccy or "").strip().upper()
        if not c and amt == 0:
            return ""
        if not c:
            return f"{amt:,}"
        return f"{c} {amt:,}"

    def _render_agreement_html(*, template_relpath: str, mapping: dict) -> str:
        """
        Render a static HTML template by string-replacing placeholder tokens.
        These templates are NOT Jinja (they use placeholders like {{ITEM NAME}}).
        """
        from pathlib import Path

        project_root = Path(__file__).absolute().parents[2]
        tpl_path = (project_root / template_relpath).absolute()
        html = tpl_path.read_text(encoding="utf-8")
        for k, v in (mapping or {}).items():
            html = html.replace(k, "" if v is None else str(v))
        return html

    def _attach_sold_view_fields(doc: dict) -> dict:
        """
        Attach a computed view-only field `_sold` (last sold_record entry) for templates.
        This keeps templates simple after removing legacy top-level sale fields.
        """
        sr = doc.get("sold_record") or []
        doc["_sold"] = sr[-1] if sr else {}
        return doc

    def _shopify_sync_info():
        """Last hourly Shopify→system sync for the collection this user sees."""
        from datetime import datetime

        if (
            not shopify_maintenance.SYNC_ENABLED
            or shopify_maintenance.TOKEN_PROVIDER.configuration_error()
        ):
            return {"enabled": False}
        try:
            jobs = items.database["background_jobs"]
            doc = jobs.find_one(
                {"_id": shopify_maintenance._collection_job_lock_id(items)}
            ) or {}
        except Exception:
            return None
        now_at = datetime.now(timezone.utc)

        def aware(value):
            if isinstance(value, datetime) and value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value if isinstance(value, datetime) else None

        last_at = aware(doc.get("finished_at"))
        lease_until = aware(doc.get("lease_until"))
        try:
            interval = float(
                doc.get("schedule_interval_hours")
                or shopify_maintenance.SYNC_INTERVAL_HOURS
            )
        except (TypeError, ValueError):
            interval = shopify_maintenance.SYNC_INTERVAL_HOURS
        stale_after = timedelta(hours=interval * 2 + 0.5)
        return {
            "enabled": True,
            "last_at": last_at,
            "ok": doc.get("last_success") is not False,
            "running": bool(doc.get("owner")) and bool(lease_until and lease_until > now_at),
            "interval_label": f"{interval:g}",
            "stale": last_at is None or now_at - last_at > stale_after,
            "stale_hours": f"{stale_after.total_seconds() / 3600:g}",
        }

    # ---------------- Items 列表（全文搜索）----------------
    @app.get("/items")
    def list_items():
        q = request.args.get("q", "").strip()
        status = request.args.get("status", "").strip()
        source_type = request.args.get("source_type", "").strip()  # BUY_IN / CONSIGNMENT
        ownership = request.args.get("ownership", "").strip().lower()
        sort = request.args.get("sort", "").strip()
        if sort not in LIST_SORTS:
            sort = ""
        # 网站状态: from the latest hourly scan of every Shopify SKU (memory only).
        website, website_scanned_at = website_snapshot()
        web = request.args.get("web", "").strip()
        if web not in WEB_FILTERS or not website_scanned_at:
            web = ""

        # pagination (cap at 1000 per page)
        try:
            page = int(request.args.get("page", "1"))
        except Exception:
            page = 1
        if page < 1:
            page = 1
        per_page = 500

        filt = {}
        last_checks = None
        both_rows = []
        if status == NOT_IN_LAST_CHECK:
            if session.get("role") == ROLE_ADMIN and inventory_check_sessions is not None:
                last_checks = _latest_checks(inventory_check_sessions)
                seen = sorted({sku for doc in last_checks for sku in doc.get("scanned_skus") or []})
                # Bags seen in both kinds of check (finished or in progress).
                by_type = {}
                for doc in last_checks:
                    by_type.setdefault(doc.get("check_type"), []).extend(doc.get("scans") or [])
                if len(by_type) == 2:
                    both_rows = scanned_in_both({"scans": by_type["store"]}, {"scans": by_type["room"]}, items)
                filt["status"] = {"$in": list(NOT_IN_LAST_CHECK_STATUSES)}
                if seen:
                    filt["sku"] = {"$nin": seen}
            else:
                status = ""
        elif status:
            filt["status"] = status
        if web:
            on_site = [sku for sku, info in website.items() if web == "any" or info["state"] == web]
            # “不在网站上” only means current 7-character SKUs; old-style ones are ignored.
            sku_rule = ({"$nin": list(website), "$regex": "^[A-Za-z0-9]{7}$"} if web == "none"
                        else {"$in": on_site})
            if "sku" in filt:
                filt["$and"] = [{"sku": filt.pop("sku")}, {"sku": sku_rule}]
            else:
                filt["sku"] = sku_rule
        if source_type:
            filt["source_type"] = source_type
        if ownership in VALID_OWNERSHIPS:
            filt["ownership"] = ownership
        elif ownership:
            ownership = ""

        if q:
            q_esc = re.escape(q[:80])
            filt["$or"] = [
                {"sku": {"$regex": q_esc, "$options": "i"}},
                {"name": {"$regex": q_esc, "$options": "i"}},
                {"name_in_EN": {"$regex": q_esc, "$options": "i"}},
                {"brand": {"$regex": q_esc, "$options": "i"}},
                {"seller_name": {"$regex": q_esc, "$options": "i"}},
                {"seller_contact": {"$regex": q_esc, "$options": "i"}},
                {"note": {"$regex": q_esc, "$options": "i"}},
                {"additional_notes_for_agreements": {"$regex": q_esc, "$options": "i"}},
                {"serial_code": {"$regex": q_esc, "$options": "i"}},
                {"tracking_number": {"$regex": q_esc, "$options": "i"}},
                {"accessories": {"$regex": q_esc, "$options": "i"}},
            ]

            # 支持按“状态中文/英文”搜索（匹配 status 字段）
            status_kw = {
                "已售出": "SOLD",
                "售出": "SOLD",
                "护理中": "REPARING",
                "已到货": "RECEIVED",
                "到货": "RECEIVED",
                "上架": "ON_SHELF",
                "预留": "RESERVED",
                "缺件": "MISSING",
                "损坏": "DAMAGED",
                "退货": "RETURNED",
                "已录入": "INBOUND",
                "未到货": "INBOUND",
            }
            for kw, st in status_kw.items():
                if kw in q:
                    filt["$or"].append({"status": st})

            q_upper = q.strip().upper()
            if q_upper in STATUS:
                filt["$or"].append({"status": q_upper})

            # 支持按日期（YYYY-MM-DD）搜索：purchase_at / sold_at，并兼容旧数据回退到 created_at
            dt0 = find_date_yyyy_mm_dd_in_text(q)
            if dt0:
                dt1 = dt0 + timedelta(days=1)
                filt["$or"].append({"purchase_at": {"$gte": dt0, "$lt": dt1}})
                # sold_at is stored in sold_record[*].sold_at
                filt["$or"].append({"sold_record.sold_at": {"$gte": dt0, "$lt": dt1}})
                filt["$or"].append({"created_at": {"$gte": dt0, "$lt": dt1}})

        total = items.count_documents(filt)
        total_pages = max(1, ceil(total / per_page)) if total else 1
        if page > total_pages:
            page = total_pages

        skip = (page - 1) * per_page
        docs = _sorted_page(items, filt, sort, skip, per_page)
        for d in docs:
            _attach_sold_view_fields(d)
        # 盘查记录: Admin only (inventory checks are Admin-only). Live, not stored.
        scan_latest = None
        if session.get("role") == ROLE_ADMIN and inventory_check_sessions is not None:
            history = scan_history_for_skus(
                inventory_check_sessions, [doc.get("sku") for doc in docs]
            )
            scan_latest = {sku: records[0] for sku, records in history.items()}

        return render_template(
            "items.html",
            shopify_sync=_shopify_sync_info(),
            scan_latest=scan_latest,
            last_checks=last_checks,
            website=website,
            website_scanned_at=website_scanned_at,
            web=web,
            WEB_FILTERS=WEB_FILTERS,
            WEBSITE_LABELS=WEBSITE_LABELS,
            both_rows=both_rows,
            NOT_IN_LAST_CHECK=NOT_IN_LAST_CHECK,
            items=docs,
            STATUS=STATUS,
            STATUS_ZH=STATUS_ZH,
            q=q,
            status=status,
            source_type=source_type,
            ownership=ownership,
            page=page,
            per_page=per_page,
            total=total,
            total_pages=total_pages,
            sort=sort,
        )

    # ---------------- 新增：收货/寄卖 两个入口 ----------------
    @app.get("/items/new/buyin")
    def item_new_buyin_form():
        return render_template(
            "item_new.html",
            entry_type="BUY_IN",
            entry_type_zh="新增收货",
            BRAND_OPTIONS=BRAND_OPTIONS,
        )

    @app.get("/items/new/consignment")
    def item_new_consignment_form():
        return render_template(
            "item_new.html",
            entry_type="CONSIGNMENT",
            entry_type_zh="新增寄卖",
            BRAND_OPTIONS=BRAND_OPTIONS,
        )

    @app.post("/items/new")
    def item_new_create():
        entry_type = (request.form.get("entry_type") or "BUY_IN").strip().upper()
        try:
            doc, _ = create_item_from_form(
                items,
                audit_logs,
                request.form,
                ownership=OWNERSHIP_ADMIN,
            )
        except ValueError:
            flash("商品名称不能为空", "error")
            back = "item_new_buyin_form" if entry_type == "BUY_IN" else "item_new_consignment_form"
            return redirect(url_for(back))

        flash("已新增商品", "ok")
        return redirect(url_for("item_detail", item_key=doc["sku"]))

    # ---------------- 商品详情 / 更新 ----------------  
    @app.get("/items/<item_key>")
    def item_detail(item_key):
        it = None
        if is_object_id(item_key):
            it = items.find_one({"_id": ObjectId(item_key)})
        if not it:
            it = items.find_one({"sku": item_key})
        if not it:
            return "未找到该商品", 404

        _attach_sold_view_fields(it)
        it["_purchase_at_local"] = format_datetime_local(
            it.get("purchase_at") or it.get("created_at")
        )

        scan_records = None
        if session.get("role") == ROLE_ADMIN and inventory_check_sessions is not None:
            scan_records = scan_history_for_skus(
                inventory_check_sessions, [it.get("sku")]
            ).get(it.get("sku"), [])

        return render_template(
            "item_detail.html",
            item=it,
            scan_records=scan_records,
            STATUS=STATUS,
            STATUS_ZH=STATUS_ZH,
            BRAND_OPTIONS=BRAND_OPTIONS,
        )

    @app.get("/items/<item_id>/receipt")
    def item_receipt(item_id):
        """
        Regenerate a receipt docx for SOLD items from the latest sold_record entry.
        This is download-only and does NOT mutate MongoDB.
        """
        try:
            oid = ObjectId(item_id)
        except Exception:
            return "invalid id", 400

        it = items.find_one({"_id": oid})
        if not it:
            return "not found", 404
        if it.get("status") != "SOLD":
            return "invalid status", 400

        sr = it.get("sold_record") or []
        if not sr:
            return "no sold_record", 400
        sold = sr[-1] or {}

        buf = generate_receipt_docx_bytes(item=it, sold=sold)

        sku = (it.get("sku") or "").strip()
        receipt_no = (sold.get("receipt_no") or "").strip()
        filename_base = receipt_no or (f"{sku}_receipt" if sku else "receipt")
        filename_base = re.sub(r"[^0-9A-Za-z._-]+", "_", filename_base).strip("_") or "receipt"
        download_name = f"{filename_base}.docx"
        try:
            return send_file(
                buf,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                as_attachment=True,
                download_name=download_name,
            )
        except TypeError:
            # Flask < 2.0 compatibility
            return send_file(
                buf,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                as_attachment=True,
                attachment_filename=download_name,
            )

    @app.get("/items/<item_id>/agreement/purchase")
    def item_purchase_agreement(item_id):
        try:
            oid = ObjectId(item_id)
        except Exception:
            return "invalid id", 400

        it = items.find_one({"_id": oid})
        if not it:
            return "not found", 404
        if (it.get("source_type") or "").upper() != "BUY_IN":
            return "invalid source_type", 400

        sku = (it.get("sku") or "").strip()
        doc_no = sku
        mapping = {
            "{{REF NUMBER}}": doc_no,
            "{{DATE}}": _dt8_date_str(it.get("purchase_at") or it.get("created_at")),
            "{{NAME}}": (it.get("seller_name") or "").strip(),
            "{{PHONE OR EMAIL}}": (it.get("seller_contact") or "").strip(),
            # Per requirement: item name uses name_in_EN
            "{{ITEM NAME}}": (it.get("name_in_EN") or "").strip(),
            "{{PURCHASE PRICE}}": _fmt_money(it.get("cost_currency") or it.get("currency") or "", it.get("cost")),
            "{{ADDITIONAL NOTE}}": (it.get("additional_notes_for_agreements") or "").strip() or "N.A.",
            "{{METHOD OF PAYMENT}}": "N.A.",
            "{{PAYMENT STATUS}}": "Paid",
        }
        html = _render_agreement_html(
            template_relpath="purchase_agreement_template/purchase_agreement.html",
            mapping=mapping,
        )
        return Response(html, mimetype="text/html; charset=utf-8")

    @app.get("/items/<item_id>/agreement/consignment")
    def item_consignment_agreement(item_id):
        try:
            oid = ObjectId(item_id)
        except Exception:
            return "invalid id", 400

        it = items.find_one({"_id": oid})
        if not it:
            return "not found", 404
        if (it.get("source_type") or "").upper() != "CONSIGNMENT":
            return "invalid source_type", 400

        buf = generate_consignment_agreement_docx_bytes(item=it)
        sku = (it.get("sku") or "").strip()
        filename_base = re.sub(r"[^0-9A-Za-z._-]+", "_", sku).strip("_") or "consignment"
        download_name = f"{filename_base}_consignment_agreement.docx"
        try:
            return send_file(
                buf,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                as_attachment=True,
                download_name=download_name,
            )
        except TypeError:
            # Flask < 2.0 compatibility
            return send_file(
                buf,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                as_attachment=True,
                attachment_filename=download_name,
            )

    @app.post("/items/<item_id>/settlement/consignment")
    def item_consignment_settlement(item_id):
        try:
            oid = ObjectId(item_id)
        except Exception:
            return "invalid id", 400
        item = items.find_one({
            "_id": oid,
            "status": "SOLD",
            "source_type": "CONSIGNMENT",
        })
        if not item:
            return "not found", 404
        try:
            payout_only = request.form.get("payout_only") == "1"
            document = generate_consignment_settlement_docx_bytes(
                item=item,
                payout_for_customer=request.form.get(
                    "payout_for_customer"
                ),
                settlement_at=now(),
                payout_only=payout_only,
            )
        except ValueError as exc:
            return str(exc), 400

        sold = (item.get("sold_record") or [{}])[-1] or {}
        filename = re.sub(
            r"[^0-9A-Za-z._-]+",
            "_",
            sold.get("receipt_no") or item.get("sku") or "settlement",
        ).strip("_") or "settlement"
        suffix = (
            "customer_payout" if payout_only else "consignment_settlement"
        )
        try:
            return send_file(
                document,
                mimetype=(
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
                as_attachment=True,
                download_name=f"{filename}_{suffix}.docx",
            )
        except TypeError:
            return send_file(
                document,
                mimetype=(
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
                as_attachment=True,
                attachment_filename=(
                    f"{filename}_{suffix}.docx"
                ),
            )

    @app.post("/items/<item_id>/update")
    def item_update(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "未找到该商品", 404

        form = request.form

        cost = money_int(form.get("cost"))

        # Only allow status change when the select exists on the page.
        status = (form.get("status") or it.get("status") or "").strip()
        name = request.form.get("name", "").strip()
        name_in_EN = request.form.get("name_in_EN", None)
        if name_in_EN is not None:
            name_in_EN = name_in_EN.strip()
        note = request.form.get("note", "").strip()
        additional_notes_for_agreements = request.form.get("additional_notes_for_agreements", None)
        if additional_notes_for_agreements is not None:
            additional_notes_for_agreements = additional_notes_for_agreements.strip()
        serial_code = request.form.get("serial_code", "").strip()
        tracking_number = request.form.get("tracking_number", "").strip()
        accessories = request.form.get("accessories", "").strip()

        purchase_at = None
        if "purchase_at" in form:
            purchase_at = parse_datetime_local_to_utc(
                form.get("purchase_at") or "",
                form.get("tz_offset_min") or "0",
            )
            if not purchase_at:
                flash("收货/寄卖时间格式无效", "error")
                return redirect(url_for("item_detail", item_key=item_id))

        brand_select = request.form.get("brand_select", "").strip()
        brand_custom = request.form.get("brand_custom", "").strip()
        brand = brand_custom if brand_select == "其他" else brand_select

        seller_name = request.form.get("seller_name", "").strip()
        seller_contact = request.form.get("seller_contact", "").strip()

        if status not in STATUS:
            flash("无效状态", "error")
            return redirect(url_for("item_detail", item_key=item_id))
        if status == "SOLD" and it.get("status") != "SOLD":
            # Selling must go through the sale form so a sold_record (price,
            # buyer, receipt) is created and Shopify inventory is set to 0.
            flash("不能在编辑页直接改为“已售出”，请使用“售出”按钮登记售出信息", "error")
            return redirect(url_for("item_detail", item_key=item_id))

        # Build $set only from fields that are actually present on the page.
        # This prevents "hidden defaults" from being written when the UI doesn't show the field.
        set_fields = {
            "name": name,
            "brand": brand,
            "seller_name": seller_name,
            "seller_contact": seller_contact,
            "cost": cost,
            "status": status,
            "note": note,
            "serial_code": serial_code,
            "tracking_number": tracking_number,
            "accessories": accessories,
            "updated_at": now(),
        }
        if name_in_EN is not None:
            set_fields["name_in_EN"] = name_in_EN
        if additional_notes_for_agreements is not None:
            set_fields["additional_notes_for_agreements"] = additional_notes_for_agreements
        if purchase_at is not None and not datetimes_same_instant(
            it.get("purchase_at") or it.get("created_at"), purchase_at
        ):
            set_fields["purchase_at"] = purchase_at

        # Optional fields only if present in form
        profit_raw = form.get("profit", None)
        if profit_raw is not None and profit_raw.strip() != "":
            set_fields["profit"] = money_int(profit_raw)
        profit_ccy_raw = form.get("profit_currency", None)
        if profit_ccy_raw is not None and profit_ccy_raw.strip() != "":
            set_fields["profit_currency"] = profit_ccy_raw.strip().upper()

        listing_price_raw = form.get("listing_price", None)
        if listing_price_raw is not None and listing_price_raw.strip() != "":
            set_fields["listing_price"] = money_int(listing_price_raw)
        listing_ccy_raw = form.get("listing_currency", None)
        if listing_ccy_raw is not None and listing_ccy_raw.strip() != "":
            set_fields["listing_currency"] = listing_ccy_raw.strip().upper()

        # NOTE: sale details are stored in sold_record; do NOT allow writing legacy top-level sold_* fields.

        sku = it.get("sku") or ""
        entries = []

        old_status = it.get("status", "")
        if status != old_status:
            entries.append(make_change_status(sku=sku, from_status=old_status, to_status=status))

        # Detail diffs: one entry per changed field in the same "Save"
        for k, v in set_fields.items():
            if k in ("updated_at", "status"):
                continue
            old_v = it.get(k, "")
            if old_v != v:
                entries.append(make_change_detail(sku=sku, target=k, from_value=old_v, to_value=v))

        items.update_one({"_id": ObjectId(item_id)}, {"$set": set_fields})
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)

        flash("商品已更新", "ok")
        return redirect(url_for("item_detail", item_key=item_id))

    # ---------------- 状态动作：到货/删除/快捷售出 ----------------
    @app.post("/items/<item_id>/action/receive")
    def action_receive(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "INBOUND":
            return "invalid status", 400

        sku = it.get("sku") or ""
        t = now()
        entries = [
            make_change_status(sku=sku, from_status="INBOUND", to_status="RECEIVED"),
            make_change_detail(sku=sku, target="received_at", from_value=it.get("received_at", ""), to_value=t),
        ]
        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "RECEIVED", "received_at": t, "updated_at": t}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/delete")
    def action_delete(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        # Item is deleted, so only write to global audit logs.
        if audit_logs is not None and it and it.get("sku"):
            insert_audit_logs(audit_logs, [
                make_change_detail(sku=it.get("sku"), target="deleted", from_value="", to_value=True)
            ])
        items.delete_one({"_id": ObjectId(item_id)})
        return "", 204

    @app.post("/items/<item_id>/action/set_tracking_number")
    def action_set_tracking_number(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "INBOUND":
            return "invalid status", 400

        data = request.get_json(silent=True) or {}
        tracking_number = (data.get("tracking_number") or "").strip()
        if not tracking_number:
            return "missing tracking_number", 400

        sku = it.get("sku") or ""
        old_v = it.get("tracking_number", "")
        if old_v == tracking_number:
            return "", 204

        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"tracking_number": tracking_number, "updated_at": now()}}
        )

        entry = make_change_detail(sku=sku, target="tracking_number", from_value=old_v, to_value=tracking_number)
        push_item_audits(items, ObjectId(item_id), [entry])
        insert_audit_logs(audit_logs, [entry])
        return "", 204

    @app.post("/items/<item_id>/action/set_serial_code")
    def action_set_serial_code(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404

        data = request.get_json(silent=True) or {}
        serial_code = (data.get("serial_code") or "").strip()
        if not serial_code:
            return "missing serial_code", 400

        sku = it.get("sku") or ""
        old_v = it.get("serial_code", "")
        if old_v == serial_code:
            return "", 204

        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"serial_code": serial_code, "updated_at": now()}}
        )

        entry = make_change_detail(sku=sku, target="serial_code", from_value=old_v, to_value=serial_code)
        push_item_audits(items, ObjectId(item_id), [entry])
        insert_audit_logs(audit_logs, [entry])
        return "", 204

    @app.post("/items/<item_id>/action/quick_arrival_repair")
    def action_quick_arrival_repair(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "INBOUND":
            return "invalid status", 400

        sku = it.get("sku") or ""
        t = now()
        entries = [
            make_change_status(sku=sku, from_status="INBOUND", to_status="REPARING"),
            make_change_detail(sku=sku, target="start_repair_at", from_value=it.get("start_repair_at", ""), to_value=t),
        ]
        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "REPARING", "start_repair_at": t, "updated_at": t}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/quick_arrival_store")
    def action_quick_arrival_store(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") not in ("INBOUND", "REPARING"):
            return "invalid status", 400

        data = request.get_json(silent=True) or {}
        batch = " ".join(str(data.get("batch") or "").split())[:200]

        sku = it.get("sku") or ""
        from_status = it.get("status") or ""
        t = now()
        entries = [
            make_change_status(sku=sku, from_status=from_status, to_status="RECEIVED"),
            make_change_detail(sku=sku, target="received_at", from_value=it.get("received_at", ""), to_value=t),
        ]
        updates = {"status": "RECEIVED", "received_at": t, "updated_at": t}
        if batch:
            # The batch goes into the note; an existing note is kept and the batch added below it.
            old_note = (it.get("note") or "").strip()
            new_note = f"{old_note}\n{batch}" if old_note else batch
            updates["note"] = new_note
            entries.append(make_change_detail(sku=sku, target="note", from_value=it.get("note", ""), to_value=new_note))
        items.update_one({"_id": ObjectId(item_id)}, {"$set": updates})
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/sale")
    def action_sale(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") not in SELLABLE_STATUSES:
            return "invalid status", 400

        sku = it.get("sku") or ""
        t = now()
        sold_price = int(it.get("listing_price", 0) or 0)
        if sold_price <= 0:
            return "invalid sold price", 400
        sold_currency = (it.get("listing_currency") or it.get("cost_currency") or it.get("currency") or "SGD")
        # Receipt default uses UTC+8 date for operator friendliness
        t8 = t.astimezone(timezone(timedelta(hours=8)))
        receipt_no = f"{t8.strftime('%Y-%m-%d')}_{sku}" if sku else t8.strftime("%Y-%m-%d")
        record = {
            "sold_at": t,
            "buyer": "",
            "sale_note": "",
            "sold_currency": sold_currency,
            "sold_price": sold_price,
            "sale_channel": "",
            "payment_method": "",
            "receipt_no": receipt_no,
        }
        entries = [
            make_change_status(sku=sku, from_status=it.get("status", ""), to_status="SOLD"),
            make_change_detail(sku=sku, target="sold_at", from_value="", to_value=t),
            make_change_detail(sku=sku, target="sold_price", from_value="", to_value=sold_price),
            make_change_detail(sku=sku, target="sold_currency", from_value="", to_value=sold_currency),
        ]
        old_status = it.get("status")
        result = items.update_one(
            {"_id": ObjectId(item_id), "status": old_status},
            {"$set": {"status": "SOLD", "updated_at": t},
             "$push": {"sold_record": record}}
        )
        if result.modified_count != 1:
            return "item status changed", 409

        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        _sync_sold_to_shopify(sku, was_linked=it.get("shopify_sku_exist") is True)
        return "", 204

    # ---------------- 到达/回滚工作流 ----------------
    @app.route("/items/<item_id>/arrival_confirm", methods=["GET", "POST"])
    def arrival_confirm(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "未找到该商品", 404

        if request.method == "GET":
            mode = (request.args.get("mode") or "").strip().lower()
            if mode not in ("repair", "store"):
                return "invalid mode", 400

            st = it.get("status")
            if mode == "repair" and st != "INBOUND":
                return "invalid status", 400
            if mode == "store" and st not in ("INBOUND", "REPARING"):
                return "invalid status", 400

            if mode == "repair":
                title = "确认到达护理时间"
                submit_text = "确认到达护理"
            else:
                title = "确认到店时间"
                submit_text = "确认到店"

            return render_template(
                "arrival_confirm.html",
                item=it,
                mode=mode,
                title=title,
                submit_text=submit_text,
            )

        mode = (request.form.get("mode") or "").strip().lower()
        if mode not in ("repair", "store"):
            return "invalid mode", 400

        st = it.get("status")
        if mode == "repair" and st != "INBOUND":
            return "invalid status", 400
        if mode == "store" and st not in ("INBOUND", "REPARING"):
            return "invalid status", 400

        confirmed_at = parse_datetime_local_to_utc(
            request.form.get("confirmed_at", ""),
            request.form.get("tz_offset_min", "0"),
        )
        if not confirmed_at:
            return "invalid confirmed_at", 400

        if mode == "repair":
            sku = it.get("sku") or ""
            entries = [
                make_change_status(sku=sku, from_status="INBOUND", to_status="REPARING"),
                make_change_detail(sku=sku, target="start_repair_at", from_value=it.get("start_repair_at", ""), to_value=confirmed_at),
            ]
            items.update_one(
                {"_id": ObjectId(item_id)},
                {"$set": {"status": "REPARING", "start_repair_at": confirmed_at, "updated_at": now()}}
            )
            push_item_audits(items, ObjectId(item_id), entries)
            insert_audit_logs(audit_logs, entries)
        else:
            sku = it.get("sku") or ""
            entries = [
                make_change_status(sku=sku, from_status=it.get("status", ""), to_status="RECEIVED"),
                make_change_detail(sku=sku, target="received_at", from_value=it.get("received_at", ""), to_value=confirmed_at),
            ]
            items.update_one(
                {"_id": ObjectId(item_id)},
                {"$set": {"status": "RECEIVED", "received_at": confirmed_at, "updated_at": now()}}
            )
            push_item_audits(items, ObjectId(item_id), entries)
            insert_audit_logs(audit_logs, entries)

        return redirect(url_for("item_detail", item_key=item_id))

    @app.post("/items/<item_id>/action/restore_inbound")
    def action_restore_inbound(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "REPARING":
            return "invalid status", 400

        sku = it.get("sku") or ""
        entries = [
            make_change_status(sku=sku, from_status="REPARING", to_status="INBOUND"),
            make_change_detail(sku=sku, target="start_repair_at", from_value=it.get("start_repair_at", ""), to_value=""),
        ]
        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "INBOUND", "updated_at": now(), "received_at": None},
             "$unset": {"start_repair_at": 1}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/restore_reparing")
    def action_restore_reparing(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "RECEIVED":
            return "invalid status", 400

        sku = it.get("sku") or ""
        entries = [
            make_change_status(sku=sku, from_status="RECEIVED", to_status="REPARING"),
            make_change_detail(sku=sku, target="received_at", from_value=it.get("received_at", ""), to_value=""),
        ]
        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "REPARING", "updated_at": now(), "received_at": None}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/restore_inbound_from_received")
    def action_restore_inbound_from_received(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "RECEIVED":
            return "invalid status", 400

        sku = it.get("sku") or ""
        entries = [
            make_change_status(sku=sku, from_status="RECEIVED", to_status="INBOUND"),
            make_change_detail(sku=sku, target="received_at", from_value=it.get("received_at", ""), to_value=""),
            make_change_detail(sku=sku, target="start_repair_at", from_value=it.get("start_repair_at", ""), to_value=""),
        ]
        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "INBOUND", "updated_at": now(), "received_at": None},
             "$unset": {"start_repair_at": 1}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204

    @app.post("/items/<item_id>/action/restore_received_from_sold")
    def action_restore_received_from_sold(item_id):
        it = items.find_one({"_id": ObjectId(item_id)})
        if not it:
            return "not found", 404
        if it.get("status") != "SOLD":
            return "invalid status", 400

        # Return/refund workflow: restore to "never sold" state.
        # - remove sold_record entirely (including the field itself)
        # - remove profit/profit_currency
        sku = it.get("sku") or ""
        entries = [make_change_status(sku=sku, from_status="SOLD", to_status="RECEIVED")]
        sr = it.get("sold_record") or []
        if sr:
            entries.append(make_change_detail(
                sku=sku,
                target="sold_record",
                from_value=f"{len(sr)} record(s)",
                to_value="",
            ))

        for k in ["profit", "profit_currency"]:
            if it.get(k, "") not in ("", None):
                entries.append(make_change_detail(sku=sku, target=k, from_value=it.get(k, ""), to_value=""))

        items.update_one(
            {"_id": ObjectId(item_id)},
            {"$set": {"status": "RECEIVED", "updated_at": now()},
             "$unset": {"sold_record": 1, "profit": 1, "profit_currency": 1}}
        )
        push_item_audits(items, ObjectId(item_id), entries)
        insert_audit_logs(audit_logs, entries)
        return "", 204


