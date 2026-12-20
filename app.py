from flask import Flask, render_template, request, redirect, url_for, flash, session, Response
from datetime import datetime
import os
import psycopg2
import psycopg2.extras
import smtplib
from email.message import EmailMessage
import csv
import io

# PostgreSQL 연결 문자열 (Railway 에서는 DATABASE_URL 환경변수가 자동 주입된다)
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://localhost/fund_plans")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin1234")

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "0") == "1"
FROM_EMAIL = os.environ.get("FROM_EMAIL", SMTP_USER)

# 사내망 PC 메일 발송 프로그램(에이전트) 인증 토큰. 대기열 조회/완료 처리 보호에 사용.
MAIL_AGENT_TOKEN = os.environ.get("MAIL_AGENT_TOKEN", "")


def _translate(sql: str) -> str:
    """sqlite 스타일 SQL 을 PostgreSQL 스타일로 변환한다 (? -> %s, IFNULL -> COALESCE)."""
    return sql.replace("?", "%s").replace("IFNULL", "COALESCE")


class _Cursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=None):
        self._cur.execute(_translate(sql), params or None)
        return self

    def executemany(self, sql, seq_of_params):
        self._cur.executemany(_translate(sql), seq_of_params)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _Connection:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        # DictCursor 행은 이름/인덱스 양쪽으로 접근 가능 (sqlite3.Row 와 호환)
        return _Cursor(self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor))

    def commit(self):
        self._conn.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()
        return False


def db_conn() -> _Connection:
    return _Connection(psycopg2.connect(DATABASE_URL))

DEPARTMENT_EMAILS = {
    "개발팀": ["wjdtmfdk51@icams.co.kr"],
    "상생협력팀": [],
    "생산기술팀": [],
    "생산팀": [],
    "설계팀": [],
    "양산품질팀": [],
    "영업관리팀": [],
    "자재관리팀": [],
    "경영관리팀": [],
}


def get_department_settings() -> dict[str, dict]:
    """DB에 저장된 부서 설정(표시이름/활성/이메일)을 읽어온다.

    반환 형식: { department_key: {"display_name": str|None, "active": bool, "emails": [str, ...]} }
    """

    settings: dict[str, dict] = {}
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT department, display_name, active, emails FROM department_settings")
        for dept, display_name, active, emails_raw in cursor.fetchall():
            if not emails_raw:
                emails_list: list[str] = []
            else:
                parts = [addr.strip() for addr in emails_raw.split(",")]
                emails_list = [addr for addr in parts if addr]
            settings[dept] = {
                "display_name": display_name,
                "active": bool(active) if active is not None else True,
                "emails": emails_list,
            }
    return settings


def save_department_settings(data: dict[str, dict]) -> None:
    """부서별 설정을 DB에 저장한다.

    data 형식: { department_key: {"display_name": str|None, "active": bool, "emails": [str, ...]} }
    """

    with db_conn() as conn:
        cursor = conn.cursor()
        for dept, info in data.items():
            display_name = info.get("display_name") or None
            active = 1 if info.get("active", True) else 0
            emails = info.get("emails", []) or []
            emails_str = ",".join([addr.strip() for addr in emails if addr.strip()]) or None
            cursor.execute(
                """
                INSERT INTO department_settings (department, display_name, active, emails)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(department) DO UPDATE SET
                    display_name = excluded.display_name,
                    active = excluded.active,
                    emails = excluded.emails
                """,
                (dept, display_name, active, emails_str),
            )
        conn.commit()


def get_department_display_name_map() -> dict[str, str]:
    """부서 키 -> 화면 표시 이름 매핑을 반환한다."""

    settings = get_department_settings()
    mapping: dict[str, str] = {}
    # DB 설정 우선
    for dept, info in settings.items():
        name = info.get("display_name") or dept
        mapping[dept] = name

    # 하드코딩된 부서들도 포함 (display_name 미설정 시 키 그대로 사용)
    for dept in DEPARTMENT_EMAILS.keys():
        mapping.setdefault(dept, dept)

    return mapping


def get_active_departments() -> list[str]:
    """새 계획 등록/알림 발송에 사용할 활성 부서 목록 키를 반환한다."""

    settings = get_department_settings()
    active_depts = {dept for dept, info in settings.items() if info.get("active", True)}

    # DB에 없는 부서들은 기본적으로 active 로 취급
    for dept in DEPARTMENT_EMAILS.keys():
        if dept not in settings:
            active_depts.add(dept)

    # fund_plans 에만 존재하는 부서도 일단 active 로 포함 (과거 데이터용)
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT department FROM fund_plans")
        for (dept,) in cursor.fetchall():
            if dept and dept not in settings:
                active_depts.add(dept)

    return sorted(active_depts)


def get_departments() -> list[str]:
    """전체 부서 키 목록을 반환한다 (활성/비활성 모두 포함)."""

    settings = get_department_settings()
    dept_keys = set(settings.keys())

    # 하드코딩된 부서
    dept_keys.update(DEPARTMENT_EMAILS.keys())

    # 실제 데이터에 존재하는 부서
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT department FROM fund_plans")
        for (dept,) in cursor.fetchall():
            if dept:
                dept_keys.add(dept)

    return sorted(dept_keys)


def compute_contract_payments(cursor, department: str | None = None) -> dict:
    """계획 id -> (해당 계약 회차의 누적지급금액) 을 돌려준다.

    계약은 (부서, 업체명, 계약금액) 으로 식별하되, 같은 키라도 앞 계약이 이미
    다 지급된(등록 합계 >= 계약금액) 뒤에 올라온 건은 새 계약(다음 회차)으로 본다.
    (예: 7월 50만원 부품 구매 완료 후 11월에 또 50만원짜리 다른 구매)
    """
    sql = """
        SELECT id, department, vendor_name, contract_amount, amount, registered_flag,
               COALESCE(contract_ref, '') AS contract_ref
        FROM fund_plans
        WHERE vendor_name IS NOT NULL AND contract_amount IS NOT NULL
    """
    params: tuple = ()
    if department is not None:
        sql += " AND department = ?"
        params = (department,)
    sql += " ORDER BY department, vendor_name, contract_amount, COALESCE(contract_ref, ''), year_month, id"
    cursor.execute(sql, params)

    row_cycle: dict[int, tuple] = {}
    cycle_paid: dict[tuple, int] = {}
    state: dict[tuple, list] = {}  # key -> [회차번호, 회차 누적]
    for r in cursor.fetchall():
        contract = int(r["contract_amount"])
        # 별도계약(contract_ref) 표시가 있으면 같은 업체+금액이라도 다른 계약으로 본다.
        key = (r["department"], r["vendor_name"], contract, r["contract_ref"] or "")
        st = state.setdefault(key, [0, 0])
        cycle_key = key + (st[0],)
        row_cycle[r["id"]] = cycle_key
        if r["registered_flag"] == 1:
            st[1] += int(r["amount"] or 0)
        cycle_paid[cycle_key] = st[1]
        if contract > 0 and st[1] >= contract:
            st[0] += 1
            st[1] = 0
    return {pid: cycle_paid[ck] for pid, ck in row_cycle.items()}


def _ensure_contract_ref_column() -> None:
    """fund_plans.contract_ref: 같은 업체+계약금액의 다른 계약을 구분하는 표시(별도계약).
    비어 있으면 기존처럼 업체명+계약금액으로 계약을 식별한다."""
    try:
        with db_conn() as conn:
            conn.cursor().execute(
                "ALTER TABLE fund_plans ADD COLUMN IF NOT EXISTS contract_ref TEXT"
            )
    except Exception:  # noqa: BLE001  (로컬 sqlite 는 IF NOT EXISTS 미지원)
        try:
            with db_conn() as conn:
                conn.cursor().execute("ALTER TABLE fund_plans ADD COLUMN contract_ref TEXT")
        except Exception:  # noqa: BLE001  (이미 있음)
            pass


def get_month_deadline(department: str, year_month: str) -> dict | None:
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT department, year_month, register_deadline, check_deadline
            FROM month_deadlines
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return dict(row)


def save_month_deadline(
    department: str,
    year_month: str,
    register_deadline: str | None,
    check_deadline: str | None,
) -> None:
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO month_deadlines (department, year_month, register_deadline, check_deadline)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(department, year_month) DO UPDATE SET
                register_deadline = excluded.register_deadline,
                check_deadline = excluded.check_deadline
            """,
            (department, year_month, register_deadline, check_deadline),
        )
        conn.commit()


def enqueue_mail(recipients: list[str], subject: str, body: str) -> None:
    """사내 PC 발송 프로그램이 가져가 보낼 메일을 대기열(mail_outbox)에 등록한다."""
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO mail_outbox (recipients, subject, body, status, created_at)
            VALUES (?, ?, ?, 'pending', ?)
            """,
            (
                ",".join(recipients),
                subject,
                body,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()


def can_edit_plan_by_deadline(department: str, year_month: str) -> bool:
    info = get_month_deadline(department, year_month)
    if not info:
        return True
    register_deadline = info.get("register_deadline")
    if not register_deadline:
        return True
    try:
        today = datetime.today().strftime("%Y-%m-%d")
        return today <= register_deadline
    except Exception:  # noqa: BLE001
        return True


def get_department_email_settings() -> dict[str, list[str]]:
    """부서별 메일 수신자 목록만 단순하게 반환한다.

    반환 형식: { department_key: [email1, email2, ...] }
    """

    settings = get_department_settings()
    email_map: dict[str, list[str]] = {}

    for dept, info in settings.items():
        emails = info.get("emails", []) or []
        email_map[dept] = emails

    # DB 에 없는 부서는 기본 DEPARTMENT_EMAILS 값을 사용
    for dept, emails in DEPARTMENT_EMAILS.items():
        if dept not in email_map:
            email_map[dept] = emails

    return email_map


def can_check_or_carry_by_deadline(department: str, year_month: str) -> bool:
    info = get_month_deadline(department, year_month)
    if not info:
        return True
    check_deadline = info.get("check_deadline")
    if not check_deadline:
        return True
    try:
        today = datetime.today().strftime("%Y-%m-%d")
        return today <= check_deadline
    except Exception:  # noqa: BLE001
        return True


def init_db() -> None:
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS fund_plans (
                id SERIAL PRIMARY KEY,
                department TEXT NOT NULL,
                year_month TEXT NOT NULL,
                amount BIGINT NOT NULL,
                deadline TEXT NOT NULL,
                vendor_name TEXT,
                description TEXT,
                contract_amount BIGINT,
                registered_flag INTEGER DEFAULT 0,
                carry_over INTEGER DEFAULT 0,
                status TEXT DEFAULT 'draft',
                created_at TEXT NOT NULL
            )
            """
        )
        # 부서별 설정(현재는 메일 수신자 목록)을 저장하는 테이블 생성
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS department_settings (
                department TEXT PRIMARY KEY,
                display_name TEXT,
                active INTEGER DEFAULT 1,
                emails TEXT
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS month_deadlines (
                department TEXT NOT NULL,
                year_month TEXT NOT NULL,
                register_deadline TEXT,
                check_deadline TEXT,
                PRIMARY KEY (department, year_month)
            )
            """
        )
        # 메일 발송 대기열: 웹은 여기에 등록만 하고, 사내 PC 발송 프로그램이 가져가 발송한다.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS mail_outbox (
                id SERIAL PRIMARY KEY,
                recipients TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                error TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        # 이월 중단(완료) 계약: 잔액이 남아 있어도 다음 달 이월 후보에서 제외한다.
        # 계약 식별 = 부서 + 업체명 + 계약금액
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS carry_stopped (
                department TEXT NOT NULL,
                vendor_name TEXT NOT NULL,
                contract_amount BIGINT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (department, vendor_name, contract_amount)
            )
            """
        )
        # 화면에서 임시저장한 부서/월: 이월 건은 이미 화면에 채워진 뒤 저장된 것이므로
        # (담당자가 지운 이월 건 포함) 임시저장 불러오기 때 이월 자동채움을 다시 하지 않는다.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS draft_carry_applied (
                department TEXT NOT NULL,
                year_month TEXT NOT NULL,
                PRIMARY KEY (department, year_month)
            )
            """
        )
        conn.commit()


app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")

init_db()
_ensure_contract_ref_column()


def get_all_plans():
    """기존 개별 계획 전체 조회 (현재는 상세 화면에서 사용 예정)."""
    is_closed = False

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, department, year_month, amount, deadline, vendor_name, description, contract_amount, registered_flag, carry_over, created_at, contract_ref
            FROM fund_plans
            ORDER BY year_month DESC, department ASC, id DESC
            """
        )
        return cursor.fetchall()


def get_department_summaries(selected_department: str | None = None):
    """부서+계획월 기준 누적 금액 및 상태 요약 조회.

    selected_department 가 주어지면 해당 부서만 필터링한다.
    """

    with db_conn() as conn:
        cursor = conn.cursor()

        base_sql = """
            SELECT
                department,
                year_month,
                SUM(amount) AS total_amount,
                MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END) AS has_closed,
                MAX(CASE WHEN status = 'draft' THEN 1 ELSE 0 END) AS has_draft,
                MAX(CASE WHEN status = 'submitted' THEN 1 ELSE 0 END) AS has_submitted,
                MIN(
                    CASE
                        WHEN registered_flag = 1 OR carry_over = 1 THEN 1
                        ELSE 0
                    END
                ) AS all_checked
            FROM fund_plans
        """

        params: list[object] = []
        if selected_department:
            base_sql += "\n            WHERE department = ?\n"
            params.append(selected_department)

        base_sql += """
            GROUP BY department, year_month
            ORDER BY year_month DESC, department ASC
        """

        cursor.execute(base_sql, params)
        rows = cursor.fetchall()

    summaries: list[dict] = []
    for row in rows:
        d = dict(row)
        if d.get("has_closed"):
            d["status_label"] = "마감"
        elif d.get("has_submitted") and d.get("all_checked"):
            # 제출된 달의 모든 건이 등록여부/이월 체크된 경우에만 체크완료
            d["status_label"] = "체크완료"
        elif d.get("has_submitted"):
            d["status_label"] = "제출완료"
        elif d.get("has_draft"):
            d["status_label"] = "임시저장"
        else:
            d["status_label"] = "미등록"
        summaries.append(d)

    return summaries


@app.route("/")
def index():
    selected_department = request.args.get("department_filter", "").strip() or None

    department_summaries = get_department_summaries(selected_department)
    today = datetime.today().strftime("%Y-%m-%d")
    # 알림/관리자용 부서 선택: 활성 부서
    departments = get_active_departments()
    name_map = get_department_display_name_map()
    # 요약 테이블에서 사용할 표시 이름을 함께 전달
    decorated_summaries = []
    for row in department_summaries:
        d = dict(row)
        dept_key = d.get("department")
        d["department_display"] = name_map.get(dept_key, dept_key)
        decorated_summaries.append(d)
    filter_options = [(dept, name_map.get(dept, dept)) for dept in departments]
    return render_template(
        "index.html",
        department_summaries=decorated_summaries,
        today=today,
        departments=departments,
        department_filter_options=filter_options,
        selected_department_filter=selected_department,
    )


@app.route("/departments/<department>/<year_month>")
def department_detail(department: str, year_month: str):
    """특정 부서+계획 월의 세부 자금계획 목록을 보여주는 화면."""
    # year_month 기준으로 전월/다음월 계산 (YYYY-MM 형식)
    prev_year_month = None
    next_year_month = None
    try:
        base_dt = datetime.strptime(year_month + "-01", "%Y-%m-%d")
        # 전월: day=1에서 month-1
        if base_dt.month == 1:
            prev_year = base_dt.year - 1
            prev_month = 12
        else:
            prev_year = base_dt.year
            prev_month = base_dt.month - 1
        prev_year_month = f"{prev_year:04d}-{prev_month:02d}"

        # 다음월: month+1
        if base_dt.month == 12:
            next_year = base_dt.year + 1
            next_month = 1
        else:
            next_year = base_dt.year
            next_month = base_dt.month + 1
        next_year_month = f"{next_year:04d}-{next_month:02d}"
    except Exception:  # noqa: BLE001
        # year_month 포맷이 예상과 다를 경우 버튼을 숨기기 위해 None 유지
        prev_year_month = None
        next_year_month = None

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, department, year_month, amount, deadline, vendor_name, description, contract_amount, registered_flag, carry_over, created_at, contract_ref
            FROM fund_plans
            WHERE department = ? AND year_month = ?
            ORDER BY deadline ASC, id DESC
            """,
            (department, year_month),
        )
        plans = cursor.fetchall()

        # 같은 계약(업체명+계약금액, 완료 후 재등록은 새 계약) 기준 누적지급금액.
        # (내용은 계약금/중도금 등 결제 단계별로 달라지므로 계약 식별 키에서 제외)
        paid_by_plan = compute_contract_payments(cursor, department)

        # 마감 여부 확인
        cursor.execute(
            """
            SELECT MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END)
            FROM fund_plans
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        row = cursor.fetchone()
        is_closed = bool(row[0]) if row and row[0] is not None else False

        # 이월 중단(완료) 처리된 계약 (업체명+계약금액)
        cursor.execute(
            "SELECT vendor_name, contract_amount FROM carry_stopped WHERE department = ?",
            (department,),
        )
        stopped_contracts = {(r[0], int(r[1])) for r in cursor.fetchall()}

    enriched_plans = []
    for row in plans:
        data = dict(row)
        contract_amount = data.get("contract_amount")
        total_paid = None
        remaining = None
        if contract_amount is not None:
            total_paid = paid_by_plan.get(data["id"], 0)
            remaining = contract_amount - total_paid
        data["total_paid"] = total_paid
        data["remaining"] = remaining
        data["carry_stopped"] = (
            contract_amount is not None
            # 별도계약(contract_ref) 표시된 건은 이월중단 대상이 아님
            and not data.get("contract_ref")
            and (data.get("vendor_name"), int(contract_amount)) in stopped_contracts
        )
        enriched_plans.append(data)

    total_contract_amount = 0
    total_amount = 0
    total_total_paid = 0
    total_remaining = 0

    for p in enriched_plans:
        if p.get("contract_amount") is not None:
            total_contract_amount += p.get("contract_amount") or 0
        total_amount += p.get("amount") or 0
        if p.get("total_paid") is not None:
            total_total_paid += p.get("total_paid") or 0
        if p.get("remaining") is not None:
            total_remaining += p.get("remaining") or 0

    today = datetime.today().strftime("%Y-%m-%d")

    # 월별 등록/체크 마감 정보 조회
    deadline_info = get_month_deadline(department, year_month) or {}
    register_deadline = deadline_info.get("register_deadline")
    check_deadline = deadline_info.get("check_deadline")
    is_register_deadline_over = False
    is_check_deadline_over = False
    if register_deadline:
        try:
            is_register_deadline_over = today > register_deadline
        except Exception:  # noqa: BLE001
            is_register_deadline_over = False
    if check_deadline:
        try:
            is_check_deadline_over = today > check_deadline
        except Exception:  # noqa: BLE001
            is_check_deadline_over = False
    # 관리자는 체크 마감일과 무관하게 수정 가능 (잠금 해제)
    if session.get("is_admin"):
        is_check_deadline_over = False
    return render_template(
        "department_detail.html",
        department=department,
        year_month=year_month,
        plans=enriched_plans,
        today=today,
        prev_year_month=prev_year_month,
        next_year_month=next_year_month,
        is_closed=is_closed,
        total_contract_amount=total_contract_amount,
        total_amount=total_amount,
        total_total_paid=total_total_paid,
        total_remaining=total_remaining,
        register_deadline=register_deadline,
        check_deadline=check_deadline,
        is_register_deadline_over=is_register_deadline_over,
        is_check_deadline_over=is_check_deadline_over,
    )


@app.route("/departments/<department>/<year_month>/export")
def export_department_plans(department: str, year_month: str):
    """특정 부서의 자금계획을 엑셀(CSV)로 다운로드한다.

    - start_ym/end_ym 쿼리 파라미터가 없는 경우: 기존처럼 특정 월(year_month) 데이터만 다운로드
    - start_ym/end_ym 이 있는 경우: 선택한 기간에 대한 월별 피벗 형태로 다운로드
    """

    start_ym = request.args.get("start_ym", "").strip()
    end_ym = request.args.get("end_ym", "").strip()
    # 관리자 전용: 전체 부서 다운로드 (scope=all)
    all_scope = request.args.get("scope") == "all" and bool(session.get("is_admin"))

    # 기간 선택이 없거나, 시작/종료가 같은 한 달인 경우: 기존 단일 월 내보내기 로직 사용
    if not start_ym or not end_ym or start_ym == end_ym:
        # start_ym 이 있으면 그것을 우선 사용하고, 없으면 URL 의 year_month 사용
        target_ym = start_ym or year_month
        with db_conn() as conn:
            cursor = conn.cursor()
            if all_scope:
                cursor.execute(
                    """
                    SELECT id, department, year_month, amount, deadline, vendor_name, description, contract_amount, registered_flag, carry_over, created_at, contract_ref
                    FROM fund_plans
                    WHERE year_month = ?
                    ORDER BY department ASC, deadline ASC, id DESC
                    """,
                    (target_ym,),
                )
            else:
                cursor.execute(
                    """
                    SELECT id, department, year_month, amount, deadline, vendor_name, description, contract_amount, registered_flag, carry_over, created_at, contract_ref
                    FROM fund_plans
                    WHERE department = ? AND year_month = ?
                    ORDER BY deadline ASC, id DESC
                    """,
                    (department, target_ym),
                )
            plans = cursor.fetchall()

            paid_by_plan = compute_contract_payments(cursor, None if all_scope else department)

        enriched_plans: list[dict] = []
        for row in plans:
            data = dict(row)
            contract_amount = data.get("contract_amount")
            total_paid = None
            remaining = None
            if contract_amount is not None:
                total_paid = paid_by_plan.get(data["id"], 0)
                remaining = contract_amount - total_paid
            data["total_paid"] = total_paid
            data["remaining"] = remaining
            enriched_plans.append(data)

        total_contract_amount = 0
        total_amount = 0
        total_total_paid = 0
        total_remaining = 0

        for p in enriched_plans:
            if p.get("contract_amount") is not None:
                total_contract_amount += p.get("contract_amount") or 0
            total_amount += p.get("amount") or 0
            if p.get("total_paid") is not None:
                total_total_paid += p.get("total_paid") or 0
            if p.get("remaining") is not None:
                total_remaining += p.get("remaining") or 0

        output = io.StringIO()
        writer = csv.writer(output)

        # 화면의 세부내역 테이블 컬럼 순서에 맞추되, 부서명을 맨 앞에 추가한다.
        # 부서, 계획 월, 업체명, 계약금액, 계획금액, 내용, 등록여부, 이월, 누적지급금액, 남은잔액, 등록일시
        header = [
            "부서",
            "계획월",
            "업체명",
            "계약금액",
            "계획금액",
            "내용",
            "등록여부",
            "이월",
            "누적지급금액",
            "남은잔액",
            "등록일시",
        ]
        writer.writerow(header)

        for p in enriched_plans:
            # year_month는 'YYYY-MM' 이지만, 엑셀이 날짜로 바꾸지 않도록 앞에 작은따옴표를 붙여 텍스트로 강제한다.
            raw_year_month = p.get("year_month") or ""
            year_month_text = f"'{raw_year_month}"  # 엑셀에서 2026-01 그대로 보이게

            registered_text = "등록" if p.get("registered_flag") else "-"
            carry_over_text = "이월" if p.get("carry_over") else "-"

            writer.writerow(
                [
                    p.get("department"),  # 부서
                    year_month_text,  # 계획월 (예: 2026-01, 텍스트로 표시)
                    p.get("vendor_name"),  # 업체명
                    p.get("contract_amount"),  # 계약금액
                    p.get("amount"),  # 계획금액
                    p.get("description"),  # 내용
                    registered_text,  # 등록여부 (텍스트)
                    carry_over_text,  # 이월 (텍스트)
                    p.get("total_paid"),  # 누적지급금액
                    p.get("remaining"),  # 남은잔액
                    p.get("created_at"),  # 등록일시
                ]
            )

        writer.writerow(
            [
                "",  # 부서 (합계 행은 비워둔다)
                "",  # 계획월
                "소계",  # 업체명 대신 소계 라벨
                total_contract_amount,
                total_amount,
                "",  # 내용
                "",  # 등록여부
                "",  # 이월
                total_total_paid,
                total_remaining,
                "",  # 등록일시
            ]
        )

        csv_data = output.getvalue().encode("utf-8-sig")
        # HTTP 헤더 인코딩 문제를 피하기 위해 파일명은 ASCII 문자만 사용한다.
        safe_department = "all_depts" if all_scope else "dept"
        filename = f"{target_ym}_{safe_department}_plans.csv"
        response = Response(csv_data, mimetype="text/csv")
        response.headers["Content-Disposition"] = f"attachment; filename={filename}"
        return response

    # 여기서부터는 기간 선택(start_ym, end_ym) 기반 엑셀 내보내기
    try:
        start_dt = datetime.strptime(start_ym + "-01", "%Y-%m-%d")
        end_dt = datetime.strptime(end_ym + "-01", "%Y-%m-%d")
    except Exception:  # noqa: BLE001
        flash("기간 형식이 올바르지 않습니다.", "error")
        return redirect(url_for("department_detail", department=department, year_month=year_month))

    if start_dt > end_dt:
        flash("시작월이 종료월보다 이후입니다.", "error")
        return redirect(url_for("department_detail", department=department, year_month=year_month))

    # 선택한 기간에 포함되는 year_month 리스트 생성
    months: list[str] = []
    cursor_dt = start_dt
    while cursor_dt <= end_dt:
        months.append(cursor_dt.strftime("%Y-%m"))
        # 다음 달로 이동
        if cursor_dt.month == 12:
            cursor_dt = cursor_dt.replace(year=cursor_dt.year + 1, month=1)
        else:
            cursor_dt = cursor_dt.replace(month=cursor_dt.month + 1)

    with db_conn() as conn:
        cursor = conn.cursor()
        if all_scope:
            cursor.execute(
                """
                SELECT
                    department,
                    vendor_name,
                    description,
                    contract_amount,
                    year_month,
                    SUM(amount) AS total_amount
                FROM fund_plans
                WHERE year_month >= ?
                  AND year_month <= ?
                  AND status = 'closed'
                GROUP BY department, vendor_name, description, contract_amount, year_month
                ORDER BY department ASC, vendor_name ASC, description ASC, contract_amount ASC, year_month ASC
                """,
                (months[0], months[-1]),
            )
        else:
            cursor.execute(
                """
                SELECT
                    vendor_name,
                    description,
                    contract_amount,
                    year_month,
                    SUM(amount) AS total_amount
                FROM fund_plans
                WHERE department = ?
                  AND year_month >= ?
                  AND year_month <= ?
                  -- 마감(closed)되지 않은 달의 금액은 기간 합계에 반영하지 않는다.
                  AND status = 'closed'
                GROUP BY vendor_name, description, contract_amount, year_month
                ORDER BY vendor_name ASC, description ASC, contract_amount ASC, year_month ASC
                """,
                (department, months[0], months[-1]),
            )
        rows = cursor.fetchall()

    # (부서,) 업체명, 내용, 계약금액 별로 월별 금액을 모은다.
    by_key: dict[tuple, dict[str, int]] = {}
    base_info: dict[tuple, tuple] = {}
    for row in rows:
        if all_scope:
            key = (row["department"], row["vendor_name"], row["description"], row["contract_amount"])
        else:
            key = (row["vendor_name"], row["description"], row["contract_amount"])
        ym = row["year_month"]
        amount = row["total_amount"] or 0
        if key not in by_key:
            by_key[key] = {}
            base_info[key] = key
        by_key[key][ym] = by_key[key].get(ym, 0) + amount

    output = io.StringIO()
    writer = csv.writer(output)
    name_map = get_department_display_name_map()

    # 월 컬럼 헤더 (M월)
    month_headers = []
    for ym in months:
        try:
            dt = datetime.strptime(ym + "-01", "%Y-%m-%d")
            label = f"{dt.month}월"
        except Exception:  # noqa: BLE001
            label = ym
        month_headers.append(label)

    # 첫 행(부서명) + 컬럼 헤더 행
    if all_scope:
        writer.writerow(["부서명", "전체 부서"])
        writer.writerow(["부서", "업체명", "내용", "계약금액"] + month_headers)
    else:
        writer.writerow(["부서명", name_map.get(department, department)])
        writer.writerow(["업체명", "내용", "계약금액"] + month_headers)

    # 데이터 행
    for key, info in base_info.items():
        if all_scope:
            dept_k, vendor_name, description, contract_amount = info
            prefix = [name_map.get(dept_k, dept_k), vendor_name, description, contract_amount]
        else:
            vendor_name, description, contract_amount = info
            prefix = [vendor_name, description, contract_amount]
        month_amounts = by_key.get(key, {})
        month_values = [month_amounts.get(ym) or 0 for ym in months]
        writer.writerow(prefix + month_values)

    # 컬럼(월)별 소계 행 추가
    month_totals: list[int] = []
    for ym in months:
        total = 0
        for k in base_info.keys():
            total += by_key.get(k, {}).get(ym, 0) or 0
        month_totals.append(total)

    if all_scope:
        writer.writerow(["소계", "", "", ""] + month_totals)
    else:
        writer.writerow(["소계", "", ""] + month_totals)

    csv_data = output.getvalue().encode("utf-8-sig")
    safe_department = "all_depts" if all_scope else "dept"
    filename = f"{start_ym}_to_{end_ym}_{safe_department}_plans.csv"
    response = Response(csv_data, mimetype="text/csv")
    response.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return response


@app.route("/departments/<department>/<year_month>/flags", methods=["POST"])
def update_plan_flags(department: str, year_month: str):
    """세부내역 화면에서 등록여부/이월 플래그를 수정한다 (마감된 월은 수정 불가)."""

    # 관리자는 체크 마감일과 무관하게 수정 가능
    if not session.get("is_admin") and not can_check_or_carry_by_deadline(department, year_month):
        flash("체크 마감일이 지나 등록여부 및 이월을 수정할 수 없습니다.", "error")
        return redirect(url_for("department_detail", department=department, year_month=year_month))

    # save: 수정 내용만 저장 / submit: 저장 + 임시저장(draft) 건을 제출완료로 전환
    action = request.form.get("action", "save")

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END)
            FROM fund_plans
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        row = cursor.fetchone()
        is_closed = bool(row[0]) if row and row[0] is not None else False

        if is_closed:
            flash("이미 마감된 계획입니다. 등록여부/이월을 수정할 수 없습니다.", "error")
            return redirect(url_for("department_detail", department=department, year_month=year_month))

        # 현재 월의 해당 부서 계획들을 모두 가져온다.
        cursor.execute(
            """
            SELECT id, amount, vendor_name, description, contract_amount, registered_flag, carry_over
            FROM fund_plans
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        rows = cursor.fetchall()

        is_admin = bool(session.get("is_admin"))

        for row in rows:
            plan_id = row["id"]
            prev_carry = row["carry_over"] or 0

            new_registered = 1 if request.form.get(f"registered_flag_{plan_id}") == "on" else 0
            new_carry = 1 if request.form.get(f"carry_over_{plan_id}") == "on" else 0

            new_vendor_name = request.form.get(f"vendor_name_{plan_id}", "").strip() or None
            new_description = request.form.get(f"description_{plan_id}", "").strip() or None

            # 계약금액/계획금액은 관리자만 수정 가능 (그 외에는 기존 값 유지)
            new_contract = row["contract_amount"]
            new_amount = row["amount"]
            if is_admin:
                contract_raw = request.form.get(f"contract_amount_{plan_id}", "").strip().replace(",", "")
                amount_raw = request.form.get(f"amount_{plan_id}", "").strip().replace(",", "")
                # 계약금액: 빈값이면 없음(None), 0보다 큰 정수면 반영, 그 외에는 기존 유지
                if contract_raw == "":
                    new_contract = None
                else:
                    try:
                        parsed_contract = int(contract_raw)
                        if parsed_contract > 0:
                            new_contract = parsed_contract
                    except ValueError:
                        pass
                # 계획금액: 0보다 큰 정수면 반영, 그 외에는 기존 유지 (NOT NULL)
                try:
                    parsed_amount = int(amount_raw)
                    if parsed_amount > 0:
                        new_amount = parsed_amount
                except ValueError:
                    pass

            # 값 변경 시 업데이트
            if (
                new_registered != row["registered_flag"]
                or new_carry != prev_carry
                or new_vendor_name != row["vendor_name"]
                or new_description != row["description"]
                or new_contract != row["contract_amount"]
                or new_amount != row["amount"]
            ):
                cursor.execute(
                    """
                    UPDATE fund_plans
                    SET registered_flag = ?, carry_over = ?, vendor_name = ?, description = ?,
                        contract_amount = ?, amount = ?
                    WHERE id = ?
                    """,
                    (new_registered, new_carry, new_vendor_name, new_description, new_contract, new_amount, plan_id),
                )

        # 최종제출: 이 부서/월의 임시저장 건을 제출완료로 전환
        if action == "submit":
            cursor.execute(
                """
                UPDATE fund_plans
                SET status = 'submitted'
                WHERE department = ? AND year_month = ? AND status = 'draft'
                """,
                (department, year_month),
            )

        conn.commit()

    if action == "submit":
        flash("최종제출되었습니다. (임시저장 건이 제출완료로 전환됨)", "success")
    else:
        flash("변경 내용이 저장되었습니다.", "success")
    return redirect(url_for("department_detail", department=department, year_month=year_month))


def load_carry_over_plans() -> list[dict]:
    """이월 후보 원본(전 부서/전 월): 이월 체크된 건 + 등록된 건 중 계약 잔액이 남은 건.
    부서/계획월 필터와 계약별 중복 제거는 select_carry_candidates 에서 한다."""
    with db_conn() as conn:
        cursor = conn.cursor()
        # 계약 회차별 누적지급 (완료된 계약 뒤에 같은 업체+금액으로 새로 올린 건은 새 계약)
        paid_by_plan = compute_contract_payments(cursor)
        cursor.execute(
            "SELECT department, vendor_name, contract_amount FROM carry_stopped"
        )
        stopped_keys = {(r[0], r[1], int(r[2])) for r in cursor.fetchall()}
        cursor.execute(
            """
            SELECT id, year_month, department, vendor_name, description, contract_amount,
                   amount, registered_flag, carry_over, COALESCE(contract_ref, '') AS contract_ref
            FROM fund_plans
            WHERE
                -- 임시저장(미제출)은 이월 대상에서 제외한다.
                status <> 'draft'
                AND (carry_over = 1 OR registered_flag = 1)
            ORDER BY year_month DESC, department ASC, vendor_name ASC, description ASC, id ASC
            """
        )
        carry_over_plans = []
        for row in cursor.fetchall():
            d = dict(row)
            contract = d.get("contract_amount")
            has_contract = contract is not None and int(contract) > 0
            # 이월 중단(완료) 처리된 계약은 제외한다.
            # (업체명+계약금액 기준. 별도계약 표시된 건은 따로 이월된다)
            if (
                contract is not None
                and not d.get("contract_ref")
                and (d["department"], d["vendor_name"], int(contract)) in stopped_keys
            ):
                continue
            if has_contract:
                remaining = int(contract) - int(paid_by_plan.get(d["id"], 0))
            else:
                remaining = int(d.get("amount") or 0)
            # 명시적으로 '이월' 체크된 건, 또는 등록된 건 중 계약 잔액이 남은 건
            if not (d["carry_over"] == 1 or (d["registered_flag"] == 1 and has_contract)):
                continue
            if remaining <= 0:
                continue
            d["remaining_amount"] = remaining
            for k in ("id", "registered_flag", "carry_over"):
                d.pop(k, None)
            carry_over_plans.append(d)
    return carry_over_plans


def select_carry_candidates(plans: list[dict], department: str, year_month: str) -> list[dict]:
    """등록 화면 자동채움과 같은 규칙으로 해당 부서/계획월의 이월 후보를 고른다.
    (선택 월 이전 건 중 계약(업체명+계약금액+별도계약)별 가장 최근 월 1건, 월/업체/내용 순 정렬)
    ※ templates/new_plan.html 의 applyCarryOver 와 규칙을 같게 유지할 것."""
    by_contract: dict[tuple, dict] = {}
    for p in plans:
        if p["department"] != department or not (p["year_month"] < year_month):
            continue
        key = (p.get("vendor_name") or "", p.get("contract_amount") or 0, p.get("contract_ref") or "")
        existing = by_contract.get(key)
        if existing is None or existing["year_month"] < p["year_month"]:
            by_contract[key] = p
    return sorted(
        by_contract.values(),
        key=lambda p: (p["year_month"], p.get("vendor_name") or "", p.get("description") or ""),
    )


@app.route("/plans/new", methods=["GET", "POST"])
def new_plan():
    if request.method == "POST":
        department = request.form.get("department", "").strip()
        year_month = request.form.get("year_month", "").strip()
        action = request.form.get("action", "save")

        if action == "submit":
            status = "submitted"
        else:
            status = "draft"

        # 부서/계획월은 필수 (없으면 저장 자체가 불가)
        if not department or not year_month:
            if not department:
                flash("부서를 입력해 주세요.", "error")
            if not year_month:
                flash("계획 월을 선택해 주세요.", "error")
            return redirect(url_for("new_plan"))

        # 등록 마감일 확인 (관리자는 마감일과 무관하게 등록/수정 가능)
        if not session.get("is_admin") and not can_edit_plan_by_deadline(department, year_month):
            flash("등록 마감일이 지나 계획을 등록/수정할 수 없습니다.", "error")
            return redirect(url_for("new_plan", department=department, year_month=year_month))
        with db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END)
                FROM fund_plans
                WHERE department = ? AND year_month = ?
                """,
                (department, year_month),
            )
            row = cursor.fetchone()
            is_closed = bool(row[0]) if row and row[0] is not None else False
        if is_closed:
            flash("이미 마감된 계획입니다. 수정하거나 등록할 수 없습니다.", "error")
            return redirect(url_for("new_plan", department=department, year_month=year_month))

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # UI 에서는 개별 행 기한을 받지 않으므로 계획 월 기준 기본값 사용 (예: YYYY-MM-12)
        deadline_raw = f"{year_month}-12"

        # 입력 행 파싱:
        #  - draft_rows : 검증 없이 입력값을 최대한 보존 (임시저장 + 제출 실패 시 보존용)
        #  - submit_rows: 최종제출용 엄격 검증 통과 행
        draft_rows: list[tuple] = []
        submit_rows: list[tuple] = []
        row_errors_all: list[str] = []

        for idx in range(1, 201):
            vendor_name = request.form.get(f"vendor_name_{idx}", "").strip()
            contract_amount_raw = request.form.get(f"contract_amount_{idx}", "").strip()
            amount_raw = request.form.get(f"amount_{idx}", "").strip()
            description = request.form.get(f"description_{idx}", "").strip()
            registered_flag_raw = request.form.get(f"registered_flag_{idx}")
            carry_over_raw = request.form.get(f"carry_over_{idx}")

            # 행 전체가 비어 있으면 건너뛴다.
            if (
                not vendor_name
                and not contract_amount_raw
                and not amount_raw
                and not description
            ):
                continue

            registered_flag = 1 if registered_flag_raw == "on" else 0
            carry_over = 1 if carry_over_raw == "on" else 0
            # 별도계약 표시 (이월 행이 원 계약에서 이어받음). 없으면 None.
            contract_ref = request.form.get(f"contract_ref_{idx}", "").strip() or None

            # 보존용(관대) 파싱: 빈/오류 값은 기본값(계약금액 None, 계획금액 0)
            lenient_contract = None
            if contract_amount_raw:
                try:
                    lenient_contract = int(contract_amount_raw)
                except ValueError:
                    lenient_contract = None
            lenient_amount = 0
            if amount_raw:
                try:
                    lenient_amount = int(amount_raw)
                except ValueError:
                    lenient_amount = 0
            draft_rows.append(
                (
                    department,
                    year_month,
                    lenient_amount,
                    deadline_raw,
                    vendor_name,
                    description,
                    lenient_contract,
                    registered_flag,
                    carry_over,
                    "draft",
                    now_str,
                    contract_ref,
                )
            )

            # 최종제출이면 엄격 검증
            if action == "submit":
                row_errors = []
                if not vendor_name:
                    row_errors.append(f"{idx}행: 업체명을 입력해 주세요.")

                contract_amount = None
                if not contract_amount_raw:
                    row_errors.append(f"{idx}행: 계약금액을 입력해 주세요.")
                else:
                    try:
                        contract_amount = int(contract_amount_raw)
                        if contract_amount <= 0:
                            row_errors.append(f"{idx}행: 계약금액은 0보다 큰 숫자로 입력해 주세요.")
                    except ValueError:
                        row_errors.append(f"{idx}행: 계약금액은 숫자로 입력해 주세요.")

                amount = None
                if not amount_raw:
                    row_errors.append(f"{idx}행: 계획금액을 입력해 주세요.")
                else:
                    try:
                        amount = int(amount_raw)
                        if amount <= 0:
                            row_errors.append(f"{idx}행: 계획금액은 0보다 큰 숫자로 입력해 주세요.")
                    except ValueError:
                        row_errors.append(f"{idx}행: 계획금액은 숫자로 입력해 주세요.")

                if row_errors:
                    row_errors_all.extend(row_errors)
                else:
                    submit_rows.append(
                        (
                            department,
                            year_month,
                            amount,
                            deadline_raw,
                            vendor_name,
                            description,
                            contract_amount,
                            registered_flag,
                            carry_over,
                            "submitted",
                            now_str,
                            contract_ref,
                        )
                    )

        if not draft_rows:
            flash("입력된 계획이 없습니다. 한 행 이상 내용을 입력해 주세요.", "error")
            return redirect(url_for("new_plan", department=department, year_month=year_month))

        def _replace_plans(rows_to_insert):
            """해당 부서/월의 기존 임시저장을 지우고 새 행들로 교체한다."""
            with db_conn() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    DELETE FROM fund_plans
                    WHERE department = ? AND year_month = ? AND status = 'draft'
                    """,
                    (department, year_month),
                )
                # 화면에서 저장 = 이월 건 반영(또는 담당자가 삭제)이 끝난 상태로 표시
                cursor.execute(
                    """
                    INSERT INTO draft_carry_applied (department, year_month) VALUES (?, ?)
                    ON CONFLICT (department, year_month) DO NOTHING
                    """,
                    (department, year_month),
                )
                cursor.executemany(
                    """
                    INSERT INTO fund_plans (
                        department, year_month, amount, deadline, vendor_name, description,
                        contract_amount, registered_flag, carry_over, status, created_at,
                        contract_ref
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )
                conn.commit()

        if action == "submit":
            if row_errors_all:
                # 제출 실패: 입력 내용을 임시저장으로 보존 (데이터 유실 방지)
                _replace_plans(draft_rows)
                for msg in row_errors_all[:15]:
                    flash(msg, "error")
                if len(row_errors_all) > 15:
                    flash(f"외 {len(row_errors_all) - 15}건의 오류가 더 있습니다.", "error")
                flash(
                    "오류가 있어 최종제출하지 못했습니다. 입력 내용은 임시저장해 두었으니 수정 후 다시 제출해 주세요.",
                    "error",
                )
                return redirect(url_for("new_plan", department=department, year_month=year_month))
            _replace_plans(submit_rows)
            flash("자금계획이 최종 제출되었습니다.", "success")
            return redirect(url_for("index"))

        # 임시저장
        _replace_plans(draft_rows)
        flash("자금계획이 임시저장되었습니다. (검증 없이 입력값 그대로 저장)", "success")
        return redirect(url_for("index"))

    today = datetime.today()
    default_year_month = today.strftime("%Y-%m")

    department = request.args.get("department", "").strip()
    selected_year_month = request.args.get("year_month", default_year_month).strip() or default_year_month

    existing_rows: list[dict] = []
    is_closed = False
    register_deadline = None
    check_deadline = None
    is_register_deadline_over = False
    if department and selected_year_month:
        with db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT vendor_name, contract_amount, amount, description, contract_ref
                FROM fund_plans
                WHERE department = ?
                  AND year_month = ?
                  AND status = 'draft'
                ORDER BY id ASC
                LIMIT 200
                """,
                (department, selected_year_month),
            )
            existing_rows = [dict(row) for row in cursor.fetchall()]

            cursor.execute(
                """
                SELECT MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END)
                FROM fund_plans
                WHERE department = ? AND year_month = ?
                """,
                (department, selected_year_month),
            )
            row = cursor.fetchone()
            is_closed = bool(row[0]) if row and row[0] is not None else False

    # 월별 등록 마감 정보 조회 (등록 화면에서는 등록 마감만 사용)
    if department and selected_year_month:
        today_str = today.strftime("%Y-%m-%d")
        info = get_month_deadline(department, selected_year_month) or {}
        register_deadline = info.get("register_deadline")
        check_deadline = info.get("check_deadline")
        if register_deadline:
            try:
                is_register_deadline_over = today_str > register_deadline
            except Exception:  # noqa: BLE001
                is_register_deadline_over = False

    # 관리자는 등록 마감일과 무관하게 등록/수정 가능 (잠금 해제)
    if session.get("is_admin"):
        is_register_deadline_over = False

    # 이월 표시된 계획 + 잔액이 남아있는 계약의 계획들을 불러와서,
    # 화면에서 선택한 부서/계획 월 기준으로 필터링해 사용한다.
    carry_over_plans = load_carry_over_plans()

    # 부서/월별 기존 자금계획 상태(임시저장/최종제출/마감)를 화면 안내용으로 수집한다.
    # (엑셀 업로드 교체 확인창 + 부서 선택 시 기존 건 안내에 사용)
    draft_keys: list[str] = []
    submitted_keys: list[str] = []
    closed_keys: list[str] = []
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT department, year_month, status FROM fund_plans")
        for dept_row, ym_row, status_row in cursor.fetchall():
            key = f"{dept_row}|{ym_row}"
            if status_row == "draft":
                draft_keys.append(key)
            elif status_row == "submitted":
                submitted_keys.append(key)
            elif status_row == "closed":
                closed_keys.append(key)

        # 화면에서 임시저장한 부서/월 (불러올 때 이월 자동채움 생략)
        cursor.execute("SELECT department, year_month FROM draft_carry_applied")
        carry_applied_keys = [f"{r[0]}|{r[1]}" for r in cursor.fetchall()]

        # 이월 중단(완료) 계약 목록 (화면에서 해제할 수 있도록 표시)
        cursor.execute(
            "SELECT department, vendor_name, contract_amount FROM carry_stopped ORDER BY department, vendor_name"
        )
        carry_stopped_list = [
            {"department": r[0], "vendor_name": r[1], "contract_amount": int(r[2])}
            for r in cursor.fetchall()
        ]

    # 부서 선택용 옵션: 활성 부서 + 표시 이름
    active_depts = get_active_departments()
    name_map = get_department_display_name_map()
    department_options = [(dept, name_map.get(dept, dept)) for dept in active_depts]

    return render_template(
        "new_plan.html",
        department=department,
        year_month=selected_year_month,
        existing_rows=existing_rows,
        is_closed=is_closed,
        carry_over_plans=carry_over_plans,
        department_options=department_options,
        register_deadline=register_deadline,
        check_deadline=check_deadline,
        is_register_deadline_over=is_register_deadline_over,
        draft_keys=draft_keys,
        submitted_keys=submitted_keys,
        closed_keys=closed_keys,
        carry_stopped_list=carry_stopped_list,
        carry_applied_keys=carry_applied_keys,
        loaded_draft_key=(
            f"{department}|{selected_year_month}" if existing_rows else ""
        ),
    )


# 엑셀 업로드/양식에서 사용하는 컬럼 헤더 (순서 유지)
EXCEL_COLUMNS = ["업체명", "계약금액", "계획금액", "내용"]


def _parse_excel_amount(value) -> int | None:
    """엑셀 셀 값을 금액(정수)으로 변환한다. 비어 있으면 None, 형식 오류면 ValueError."""

    if value is None:
        return None
    if isinstance(value, bool):
        # bool 은 int 의 하위 타입이라 명시적으로 거른다.
        raise ValueError("숫자가 아닙니다.")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError("금액은 정수여야 합니다.")
    # 문자열: 콤마/공백/'원' 등을 제거하고 정수로 변환
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace(",", "").replace(" ", "").replace("원", "")
    return int(cleaned)


@app.route("/plans/template")
def download_plan_template():
    """각 부서에 배포할 자금계획 등록용 기본 엑셀(.xlsx) 양식을 다운로드한다."""

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "자금계획"

    # 1행: 제목
    ws.merge_cells("A1:D1")
    title_cell = ws["A1"]
    title_cell.value = "자금계획 등록 양식"
    title_cell.font = Font(size=14, bold=True)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 26

    # 2행: 안내 문구
    ws.merge_cells("A2:D2")
    note_cell = ws["A2"]
    note_cell.value = (
        "※ 업체명·계약금액·계획금액은 필수, 내용은 선택입니다. "
        "금액은 숫자만 입력하세요(콤마 자동 처리). "
        "부서·계획월은 업로드 화면에서 선택합니다. 5행부터 입력(최대 200건)."
    )
    note_cell.font = Font(size=9, color="666666")
    note_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 30

    # 3행: 중요 안내 (등록 화면과 동일한 내용) — 노란 배경 강조
    amber_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    ws.merge_cells("A3:D3")
    warn_cell = ws["A3"]
    warn_cell.value = (
        "⚠️ 중요 — 엑셀 업로드는 계약금액이 해당 계획 월에 전액 지급되는 일시불 건, "
        "또는 분납 건의 1차 지급분을 반영할 때만 사용하세요. "
        "기존에 작성된 건 중 잔액이 남아 있는 경우에는 다음 달로 자동 이월되므로, "
        "엑셀로 다시 등록하면 중복 작성될 수 있습니다."
    )
    warn_cell.font = Font(size=10, bold=True, color="92400E")
    warn_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    # 병합된 영역 전체에 배경색 적용
    for col in range(1, 5):
        ws.cell(row=3, column=col).fill = amber_fill
    ws.row_dimensions[3].height = 50

    # 4행: 컬럼 헤더
    header_fill = PatternFill(start_color="4F46E5", end_color="4F46E5", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for col_idx, header in enumerate(EXCEL_COLUMNS, start=1):
        cell = ws.cell(row=4, column=col_idx, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    # 컬럼 너비
    widths = {"A": 24, "B": 18, "C": 18, "D": 40}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width

    # 입력 영역(빈 200행): 테두리 + 금액 열 콤마 서식
    # 계약금액(2열)/계획금액(3열)은 숫자만 입력해도 천 단위 콤마로 표시되도록 한다.
    money_align = Alignment(horizontal="right", vertical="center")
    for r in range(5, 205):
        for c in range(1, 5):
            cell = ws.cell(row=r, column=c)
            cell.border = border
            if c in (2, 3):
                cell.number_format = "#,##0"
                cell.alignment = money_align

    ws.freeze_panes = "A5"

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    response = Response(
        output.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Content-Disposition"] = "attachment; filename=fund_plan_template.xlsx"
    return response


@app.route("/plans/carry_candidates")
def carry_candidates_json():
    """등록 화면 '이월 후보에서 추가' 용: 해당 부서/계획월의 이월 후보 목록(JSON).
    이미 그 달 계획에 같은 계약(업체명+계약금액+별도계약)이 있으면 in_month=True 로 표시한다."""
    department = (request.args.get("department") or "").strip()
    year_month = (request.args.get("year_month") or "").strip()
    if not department or not year_month:
        return {"ok": False, "error": "부서와 계획 월을 선택하세요."}, 400
    candidates = select_carry_candidates(load_carry_over_plans(), department, year_month)
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT vendor_name, contract_amount, COALESCE(contract_ref, '') AS contract_ref
            FROM fund_plans WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        month_keys = {
            (r[0] or "", int(r[1]) if r[1] is not None else None, r[2] or "")
            for r in cursor.fetchall()
        }
    items = []
    for p in candidates:
        contract = p.get("contract_amount")
        key = (p.get("vendor_name") or "", int(contract) if contract is not None else None, p.get("contract_ref") or "")
        items.append({
            "year_month": p["year_month"],
            "vendor_name": p.get("vendor_name"),
            "description": p.get("description"),
            "contract_amount": int(contract) if contract is not None else None,
            "contract_ref": p.get("contract_ref") or "",
            "remaining_amount": int(p.get("remaining_amount") or 0),
            "in_month": key in month_keys,
        })
    return {"ok": True, "items": items}


@app.route("/plans/carry_excel")
def download_carry_excel():
    """등록 화면에 나타나는 이월 항목(선택 부서/계획월)을 검토용 엑셀로 내려받는다.
    업로드용 양식이 아니다 (별도계약 표시 등이 업로드로는 유지되지 않음)."""
    from urllib.parse import quote
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side

    department = (request.args.get("department") or "").strip()
    year_month = (request.args.get("year_month") or "").strip()
    if not department or not year_month:
        flash("부서와 계획 월을 먼저 선택하세요.", "error")
        return redirect(url_for("new_plan"))

    candidates = select_carry_candidates(load_carry_over_plans(), department, year_month)
    dept_name = get_department_display_name_map().get(department, department)

    wb = Workbook()
    ws = wb.active
    ws.title = "이월항목"
    headers = ["No", "최근 계획월", "업체명", "내용", "계약금액", "누적지급", "남은잔액", "비고"]
    ncol = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    ws["A1"].value = f"{dept_name} {year_month} 자금계획 이월항목 (검토용)"
    ws["A1"].font = Font(size=14, bold=True)
    ws.row_dimensions[1].height = 26
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncol)
    ws["A2"].value = (
        f"※ {datetime.now().strftime('%Y-%m-%d %H:%M')} 기준. 등록 화면 자동 이월과 같은 목록입니다. "
        "검토용 파일이며, 이 파일을 그대로 엑셀 업로드하지 마세요(중복 등록됨)."
    )
    ws["A2"].font = Font(size=9, color="666666")

    header_fill = PatternFill(start_color="4F46E5", end_color="4F46E5", fill_type="solid")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for ci, h in enumerate(headers, start=1):
        cell = ws.cell(row=4, column=ci, value=h)
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    r = 5
    totals = [0, 0, 0]
    for i, p in enumerate(candidates, start=1):
        contract = p.get("contract_amount")
        remaining = int(p.get("remaining_amount") or 0)
        paid = max(int(contract) - remaining, 0) if contract is not None else None
        note = "별도계약" if p.get("contract_ref") else ""
        values = [i, p["year_month"], p.get("vendor_name") or "", p.get("description") or "",
                  int(contract) if contract is not None else None, paid, remaining, note]
        for ci, v in enumerate(values, start=1):
            cell = ws.cell(row=r, column=ci, value=v)
            cell.border = border
            if ci in (5, 6, 7):
                cell.number_format = "#,##0"
        totals[0] += int(contract or 0)
        totals[1] += int(paid or 0)
        totals[2] += remaining
        r += 1

    ws.cell(row=r, column=4, value=f"합계 ({len(candidates)}건)").font = Font(bold=True)
    for ci, v in zip((5, 6, 7), totals):
        cell = ws.cell(row=r, column=ci, value=v)
        cell.number_format = "#,##0"
        cell.font = Font(bold=True)
    for ci in range(1, ncol + 1):
        ws.cell(row=r, column=ci).border = border
        ws.cell(row=r, column=ci).fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    for col, width in {"A": 6, "B": 12, "C": 18, "D": 60, "E": 16, "F": 16, "G": 16, "H": 10}.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A5"

    output = io.BytesIO()
    wb.save(output)
    filename = f"이월항목_{dept_name}_{year_month}.xlsx"
    response = Response(
        output.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Content-Disposition"] = (
        f"attachment; filename=carry_{year_month}.xlsx; filename*=UTF-8''{quote(filename)}"
    )
    return response


@app.route("/plans/upload", methods=["POST"])
def upload_plan_excel():
    """엑셀 파일을 업로드해 세부 자금계획을 임시저장(draft)으로 일괄 등록한다.

    등록 후에는 등록 화면(new_plan)으로 이동해 내용을 검토한 뒤 최종 제출하도록 한다.
    """

    department = request.form.get("department", "").strip()
    year_month = request.form.get("year_month", "").strip()

    def back():
        return redirect(url_for("new_plan", department=department, year_month=year_month))

    if not department or not year_month:
        flash("부서와 계획 월을 먼저 선택해 주세요.", "error")
        return back()

    upload = request.files.get("excel_file")
    if upload is None or not upload.filename:
        flash("업로드할 엑셀 파일을 선택해 주세요.", "error")
        return back()

    if not upload.filename.lower().endswith(".xlsx"):
        flash("엑셀(.xlsx) 파일만 업로드할 수 있습니다.", "error")
        return back()

    # 등록 마감일 확인 (관리자는 마감일과 무관하게 업로드 가능)
    if not session.get("is_admin") and not can_edit_plan_by_deadline(department, year_month):
        flash("등록 마감일이 지나 계획을 등록할 수 없습니다.", "error")
        return back()

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT MAX(CASE WHEN status = 'closed' THEN 1 ELSE 0 END)
            FROM fund_plans
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        row = cursor.fetchone()
        is_closed = bool(row[0]) if row and row[0] is not None else False
    if is_closed:
        flash("이미 마감된 계획입니다. 등록할 수 없습니다.", "error")
        return back()

    # 엑셀 파싱
    from openpyxl import load_workbook

    try:
        wb = load_workbook(upload, read_only=True, data_only=True)
    except Exception:  # noqa: BLE001
        flash("엑셀 파일을 읽을 수 없습니다. 양식 파일이 맞는지 확인해 주세요.", "error")
        return back()

    ws = wb.active
    all_rows = list(ws.iter_rows(values_only=True))
    wb.close()

    # 헤더 행 찾기: '업체명' 이 포함된 행을 헤더로 간주
    header_row_idx = None
    col_map: dict[str, int] = {}
    for idx, cells in enumerate(all_rows):
        normalized = [str(c).strip() if c is not None else "" for c in cells]
        if "업체명" in normalized:
            header_row_idx = idx
            for col_idx, name in enumerate(normalized):
                if name in EXCEL_COLUMNS:
                    col_map[name] = col_idx
            break

    if header_row_idx is None or "업체명" not in col_map or "계획금액" not in col_map:
        flash(
            "엑셀 양식을 확인해 주세요. '업체명', '계획금액' 머리글이 있는 양식 파일이 필요합니다.",
            "error",
        )
        return back()

    errors: list[str] = []
    rows_to_insert: list[tuple] = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    deadline_raw = f"{year_month}-12"
    MAX_ROWS = 200

    def cell_value(cells, name):
        col = col_map.get(name)
        if col is None or col >= len(cells):
            return None
        return cells[col]

    for offset, cells in enumerate(all_rows[header_row_idx + 1:]):
        excel_row_no = header_row_idx + 2 + offset  # 사용자에게 보여줄 실제 엑셀 행 번호

        vendor_raw = cell_value(cells, "업체명")
        contract_raw = cell_value(cells, "계약금액")
        amount_raw = cell_value(cells, "계획금액")
        desc_raw = cell_value(cells, "내용")

        vendor_name = str(vendor_raw).strip() if vendor_raw is not None else ""
        description = str(desc_raw).strip() if desc_raw is not None else ""

        # 행 전체가 비어 있으면 건너뛴다.
        if (
            not vendor_name
            and (contract_raw is None or str(contract_raw).strip() == "")
            and (amount_raw is None or str(amount_raw).strip() == "")
            and not description
        ):
            continue

        if len(rows_to_insert) >= MAX_ROWS:
            errors.append(f"한 번에 최대 {MAX_ROWS}건까지만 등록할 수 있습니다.")
            break

        row_errors: list[str] = []

        if not vendor_name:
            row_errors.append(f"{excel_row_no}행: 업체명을 입력해 주세요.")

        contract_amount = None
        try:
            contract_amount = _parse_excel_amount(contract_raw)
            if contract_amount is None:
                row_errors.append(f"{excel_row_no}행: 계약금액을 입력해 주세요.")
            elif contract_amount <= 0:
                row_errors.append(f"{excel_row_no}행: 계약금액은 0보다 큰 숫자로 입력해 주세요.")
        except (ValueError, TypeError):
            row_errors.append(f"{excel_row_no}행: 계약금액은 숫자로 입력해 주세요.")

        amount = None
        try:
            amount = _parse_excel_amount(amount_raw)
            if amount is None:
                row_errors.append(f"{excel_row_no}행: 계획금액을 입력해 주세요.")
            elif amount <= 0:
                row_errors.append(f"{excel_row_no}행: 계획금액은 0보다 큰 숫자로 입력해 주세요.")
        except (ValueError, TypeError):
            row_errors.append(f"{excel_row_no}행: 계획금액은 숫자로 입력해 주세요.")

        if row_errors:
            errors.extend(row_errors)
            continue

        rows_to_insert.append(
            (
                department,
                year_month,
                amount,
                deadline_raw,
                vendor_name,
                description or None,
                contract_amount,
                0,  # registered_flag
                0,  # carry_over
                "draft",
                now_str,
            )
        )

    if errors:
        # 오류가 너무 많으면 앞부분만 보여준다.
        for msg in errors[:15]:
            flash(msg, "error")
        if len(errors) > 15:
            flash(f"외 {len(errors) - 15}건의 오류가 더 있습니다.", "error")
        return back()

    if not rows_to_insert:
        flash("엑셀에서 등록할 자금계획을 찾지 못했습니다. 내용을 입력했는지 확인해 주세요.", "error")
        return back()

    with db_conn() as conn:
        cursor = conn.cursor()
        # 수동 등록과 동일하게, 해당 부서/월의 기존 임시저장 건을 교체한다.
        cursor.execute(
            """
            DELETE FROM fund_plans
            WHERE department = ?
              AND year_month = ?
              AND status = 'draft'
            """,
            (department, year_month),
        )
        # 엑셀로 교체된 임시저장은 이월 건이 없으므로, 불러올 때 이월 자동채움을 다시 하도록 한다.
        cursor.execute(
            "DELETE FROM draft_carry_applied WHERE department = ? AND year_month = ?",
            (department, year_month),
        )
        cursor.executemany(
            """
            INSERT INTO fund_plans (
                department,
                year_month,
                amount,
                deadline,
                vendor_name,
                description,
                contract_amount,
                registered_flag,
                carry_over,
                status,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )
        conn.commit()

    flash(
        f"엑셀에서 {len(rows_to_insert)}건을 임시저장했습니다. 내용을 검토한 뒤 최종 제출해 주세요.",
        "success",
    )
    return back()


@app.route("/departments/<department>/<year_month>/close", methods=["POST"])
def close_plan_month(department: str, year_month: str):
    """관리자 전용: 특정 부서/계획 월 자금계획을 마감 상태로 변경한다."""

    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(url_for("index"))

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE fund_plans
            SET status = 'closed'
            WHERE department = ? AND year_month = ?
            """,
            (department, year_month),
        )
        conn.commit()

    flash(f"{department} / {year_month} 자금계획이 마감되었습니다.", "success")
    return redirect(url_for("index"))


@app.route("/departments/<department>/<year_month>/reopen", methods=["POST"])
def reopen_plan_month(department: str, year_month: str):
    """관리자 전용: 특정 부서/계획 월 자금계획의 마감을 해제한다."""

    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(url_for("index"))

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE fund_plans
            SET status = 'submitted'
            WHERE department = ? AND year_month = ? AND status = 'closed'
            """,
            (department, year_month),
        )
        conn.commit()

    flash(f"{department} / {year_month} 자금계획 마감이 해제되었습니다.", "success")
    return redirect(url_for("index"))


@app.route("/admin/departments", methods=["GET", "POST"])
def admin_departments():
    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(url_for("index"))

    departments = get_departments()

    if request.method == "POST":
        # 기존 부서 설정 업데이트
        settings: dict[str, dict] = {}
        for dept in departments:
            display_name = request.form.get(f"display_name_{dept}", "").strip() or None
            active_flag = request.form.get(f"active_{dept}") == "on"
            emails_raw = request.form.get(f"emails_{dept}", "").strip()
            if emails_raw:
                parts = [addr.strip() for addr in emails_raw.split(",")]
                emails = [addr for addr in parts if addr]
            else:
                emails = []

            settings[dept] = {
                "display_name": display_name,
                "active": active_flag,
                "emails": emails,
            }

        # 새 부서 추가
        new_key = request.form.get("new_department_key", "").strip()
        new_display_name = request.form.get("new_display_name", "").strip() or None
        new_emails_raw = request.form.get("new_emails", "").strip()
        new_emails: list[str] = []
        if new_emails_raw:
            parts = [addr.strip() for addr in new_emails_raw.split(",")]
            new_emails = [addr for addr in parts if addr]

        if new_key:
            # 새 부서 키가 기존과 중복되지 않도록 보호
            if new_key in settings:
                flash("이미 존재하는 부서 키입니다. 다른 이름을 사용해 주세요.", "error")
            else:
                settings[new_key] = {
                    "display_name": new_display_name or new_key,
                    "active": True,
                    "emails": new_emails,
                }

        save_department_settings(settings)
        flash("부서별 설정이 저장되었습니다.", "success")
        return redirect(url_for("admin_departments"))

    # GET 요청: 화면에 보여줄 현재 설정값 준비
    db_settings = get_department_settings()
    display_names: dict[str, str] = {}
    active_flags: dict[str, bool] = {}
    email_settings_str: dict[str, str] = {}

    for dept in departments:
        info = db_settings.get(dept)
        if info is not None:
            display_names[dept] = info.get("display_name") or dept
            active_flags[dept] = info.get("active", True)
            emails = info.get("emails", [])
        else:
            display_names[dept] = dept
            active_flags[dept] = True
            emails = DEPARTMENT_EMAILS.get(dept, [])
        email_settings_str[dept] = ", ".join(emails)

    return render_template(
        "admin_departments.html",
        departments=departments,
        display_names=display_names,
        active_flags=active_flags,
        email_settings=email_settings_str,
    )


@app.route("/departments/notify", methods=["POST"])
def send_department_notification():
    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(url_for("index"))

    department = request.form.get("department", "").strip()
    year_month = request.form.get("year_month", "").strip()
    plan_deadline = request.form.get("plan_deadline", "").strip()
    check_deadline = request.form.get("check_deadline", "").strip()

    if not department or not year_month:
        flash("부서와 계획 월을 모두 입력해 주세요.", "error")
        return redirect(url_for("index"))

    if not plan_deadline and not check_deadline:
        flash("자금계획 등록 마감일 또는 체크 마감일 중 하나 이상을 입력해 주세요.", "error")
        return redirect(url_for("index"))

    db_settings = get_department_email_settings()
    name_map = get_department_display_name_map()

    try:
        ym_dt = datetime.strptime(year_month, "%Y-%m")
        year_month_kr = f"{ym_dt.year}년 {ym_dt.month}월"
    except Exception:  # noqa: BLE001
        year_month_kr = year_month

    def _fmt(date_str):
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            return f"{dt.year}년 {dt.month}월 {dt.day}일"
        except Exception:  # noqa: BLE001
            return date_str

    def _build(dept_key):
        dept_display = name_map.get(dept_key, dept_key)
        subject = f"[{dept_display}] {year_month} 자금계획 등록/체크 요청"
        lines = [
            f"안녕하세요. {dept_display} 자금계획 담당자님.",
            "",
            f"{year_month_kr} 기준",
            "",
        ]
        if plan_deadline:
            lines.append(f"1. 자금계획 시스템 등록기한은 {_fmt(plan_deadline)}입니다.")
        if check_deadline:
            lines.append(f"2. 제출된 자금계획의 '등록여부(전표)' 및 '이월' 체크 기한은 {_fmt(check_deadline)}입니다.")
        lines.extend(["", "감사합니다."])
        return subject, "\n".join(lines)

    # 회사 메일서버는 사내망에서만 발송 가능하므로, 웹은 대기열(mail_outbox)에 등록만 하고
    # 사내 PC의 발송 프로그램(mail_agent.py)이 가져가 실제 발송한다.
    targets = get_active_departments() if department == "ALL" else [department]
    queued = 0
    for dept in targets:
        save_month_deadline(dept, year_month, plan_deadline or None, check_deadline or None)
        recipients = db_settings.get(dept) if dept in db_settings else DEPARTMENT_EMAILS.get(dept, [])
        recipients = [addr for addr in (recipients or []) if addr]
        if not recipients:
            continue
        subject, body = _build(dept)
        enqueue_mail(recipients, subject, body)
        queued += 1

    if queued > 0:
        flash(
            f"{queued}개 부서 메일이 발송 대기열에 등록되었습니다. "
            "PC의 메일 발송 프로그램이 실행 중이면 곧 발송됩니다.",
            "success",
        )
    else:
        flash("발송할 수신자가 설정된 부서가 없습니다.", "error")
    return redirect(url_for("index"))


@app.route("/departments/<department>/carry-stop", methods=["POST"])
def carry_stop(department: str):
    """관리자 전용: 계약(업체명+계약금액)의 이월을 중단(action=stop)하거나 다시 허용(action=resume)한다."""

    if not session.get("is_admin"):
        return {"ok": False, "error": "관리자만 이월중단/해제를 할 수 있습니다."}, 403

    vendor_name = request.form.get("vendor_name", "").strip()
    contract_raw = request.form.get("contract_amount", "").replace(",", "").strip()
    action = request.form.get("action", "stop")

    if not vendor_name:
        return {"ok": False, "error": "업체명이 없습니다."}, 400
    try:
        contract_amount = int(contract_raw)
    except ValueError:
        return {"ok": False, "error": "계약금액이 올바르지 않습니다."}, 400

    with db_conn() as conn:
        cursor = conn.cursor()
        if action == "resume":
            cursor.execute(
                """
                DELETE FROM carry_stopped
                WHERE department = ? AND vendor_name = ? AND contract_amount = ?
                """,
                (department, vendor_name, contract_amount),
            )
        else:
            cursor.execute(
                """
                INSERT INTO carry_stopped (department, vendor_name, contract_amount, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (department, vendor_name, contract_amount) DO NOTHING
                """,
                (department, vendor_name, contract_amount, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
        conn.commit()
    return {"ok": True}


@app.route("/mail/outbox/pending")
def mail_outbox_pending():
    """PC 발송 프로그램 전용: 발송 대기(pending) 메일 목록 반환 (토큰 필요)."""
    if not MAIL_AGENT_TOKEN or request.args.get("token") != MAIL_AGENT_TOKEN:
        return ("unauthorized", 401)
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, recipients, subject, body
            FROM mail_outbox
            WHERE status = 'pending'
            ORDER BY id ASC
            LIMIT 50
            """
        )
        jobs = [dict(row) for row in cursor.fetchall()]
    return {"jobs": jobs}


@app.route("/mail/outbox/<int:job_id>/done", methods=["POST"])
def mail_outbox_done(job_id: int):
    """PC 발송 프로그램 전용: 발송 결과 기록 (토큰 필요)."""
    if not MAIL_AGENT_TOKEN or request.args.get("token") != MAIL_AGENT_TOKEN:
        return ("unauthorized", 401)
    status = request.form.get("status", "sent")
    if status not in ("sent", "failed"):
        status = "sent"
    error = request.form.get("error", "").strip() or None
    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE mail_outbox SET status = ?, error = ?, sent_at = ? WHERE id = ?",
            (status, error, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), job_id),
        )
        conn.commit()
    return {"ok": True}


@app.route("/departments/set-deadline", methods=["POST"])
def set_month_deadline_route():
    """관리자 전용: 메일 발송 없이 등록/체크 마감 기한만 계획월에 저장한다."""

    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(url_for("index"))

    department = request.form.get("department", "").strip()
    year_month = request.form.get("year_month", "").strip()
    plan_deadline = request.form.get("plan_deadline", "").strip()
    check_deadline = request.form.get("check_deadline", "").strip()

    if not department or not year_month:
        flash("부서와 계획 월을 모두 입력해 주세요.", "error")
        return redirect(url_for("index"))

    if not plan_deadline and not check_deadline:
        flash("등록 마감일 또는 체크 마감일 중 하나 이상을 입력해 주세요.", "error")
        return redirect(url_for("index"))

    if department == "ALL":
        targets = get_active_departments()
    else:
        targets = [department]

    for dept in targets:
        save_month_deadline(dept, year_month, plan_deadline or None, check_deadline or None)

    name_map = get_department_display_name_map()
    if department == "ALL":
        flash(f"{len(targets)}개 부서에 {year_month} 마감 기한이 설정되었습니다.", "success")
    else:
        flash(
            f"{name_map.get(department, department)} / {year_month} 마감 기한이 설정되었습니다.",
            "success",
        )
    return redirect(url_for("index"))


@app.route("/plans/<int:plan_id>/admin-delete", methods=["POST"])
def admin_delete_plan(plan_id: int):
    if not session.get("is_admin"):
        flash("관리자 권한이 필요합니다.", "error")
        return redirect(request.referrer or url_for("index"))

    department = request.args.get("department")
    year_month = request.args.get("year_month")

    with db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM fund_plans WHERE id = ?", (plan_id,))
        conn.commit()

    flash("선택한 자금계획이 삭제되었습니다.", "success")

    if department and year_month:
        return redirect(url_for("department_detail", department=department, year_month=year_month))
    return redirect(url_for("index"))


@app.route("/admin/login", methods=["POST"])
def admin_login():
    password = request.form.get("password", "")
    if password == ADMIN_PASSWORD:
        session["is_admin"] = True
        flash("관리자 모드로 전환되었습니다.", "success")
    else:
        session.pop("is_admin", None)
        flash("관리자 비밀번호가 올바르지 않습니다.", "error")

    next_url = request.referrer or url_for("index")
    return redirect(next_url)


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    flash("관리자 모드가 해제되었습니다.", "success")
    next_url = request.referrer or url_for("index")
    return redirect(next_url)


if __name__ == "__main__":
    app.run(debug=True)
