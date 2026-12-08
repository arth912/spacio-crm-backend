import uuid
import secrets
import logging
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Header
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, exists
from sqlalchemy.orm import load_only, lazyload, selectinload

from db import get_db
import models
import schemas
from deps import (
    hash_password,
    verify_password,
    create_access_token,
    RAZORPAY_KEY_ID,
    razor_client,
    require_authenticated_user_id,
    set_cached_token_version,
    clear_cached_token_version,
    PAYMENT_ENABLED,
    new_user_is_approved,
    EMAIL_VERIFICATION_ENABLED,
    GOOGLE_CLIENT_ID,
)
from ratelimit import rate_limit, check_rate, email_key
from otp_store import issue_otp, verify_otp, OTP_RESEND_COOLDOWN_SECONDS
from email_utils import (
    send_email,
    get_verification_html,
    get_reset_password_html,
    get_payment_confirmation_html,
    get_welcome_html,
)

logger = logging.getLogger(__name__)

PLAN_AMOUNTS = {"monthly": 49900, "yearly": 499900}  # paise
PLAN_DAYS = {"monthly": 30, "yearly": 365}

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])

async def _issue_or_429(purpose: str, user_id: str) -> str:
    """Issue an OTP, or 429 if the resend cooldown / lockout is active (for endpoints that already reveal existence)."""
    code = await issue_otp(purpose, user_id)
    if code is None:
        raise HTTPException(
            status_code=429,
            detail="Please wait a minute before requesting another code.",
            headers={"Retry-After": str(OTP_RESEND_COOLDOWN_SECONDS)},
        )
    return code

def _tokens(user: models.User) -> models.UserAuthTokens:
    """OTP/reset state row for a user (creates it if missing). Requires auth_tokens to be eager-loaded."""
    if user.auth_tokens is None:
        user.auth_tokens = models.UserAuthTokens()
    return user.auth_tokens

_WITH_TOKENS = selectinload(models.User.auth_tokens)

def _grant_access_without_payment(user: models.User, now: datetime) -> None:
    """PAYMENT_ENABLED=false: the account is usable immediately (no end date)."""
    user.payment_status = "paid"
    user.status = "active"
    user.is_approved = True
    user.access_start = None
    user.access_end = None


@router.get("/config")
async def public_config():
    """Switches the signup UI needs before anyone is signed in."""
    return {
        "payment_enabled": PAYMENT_ENABLED,
        "email_verification_enabled": EMAIL_VERIFICATION_ENABLED,
        "google_client_id": GOOGLE_CLIENT_ID or None,
        "plans": {k: {"amount": v, "days": PLAN_DAYS[k]} for k, v in PLAN_AMOUNTS.items()},
    }


@router.post("/register", response_model=schemas.RegisterResponse, dependencies=[Depends(rate_limit("register", 5, 600, fail_closed=EMAIL_VERIFICATION_ENABLED))])
async def register(user_data: schemas.UserRegister, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(models.User).options(_WITH_TOKENS).where(models.User.email == user_data.email))
    existing_user = result.scalars().first()
    
    hashed = await run_in_threadpool(hash_password, user_data.password)
    await check_rate("register-email", email_key(user_data.email), 5, 600, fail_closed=EMAIL_VERIFICATION_ENABLED)
    code = None
    now = datetime.utcnow()
    # Public self-registration can never create an Admin
    safe_role = "Sales" if user_data.role == "Sales" else "Designer"
    
    if existing_user:
        if existing_user.is_email_verified:
            raise HTTPException(status_code=400, detail="Email is already registered")
        else:
            existing_user.name = user_data.name
            existing_user.password_hash = hashed
            existing_user.phone = user_data.phone
            existing_user.company_logo = user_data.company_logo
            existing_user.selected_plan = user_data.selected_plan
            existing_user.is_email_verified = not EMAIL_VERIFICATION_ENABLED
            if not PAYMENT_ENABLED:
                _grant_access_without_payment(existing_user, now)
            if EMAIL_VERIFICATION_ENABLED:
                code = await _issue_or_429("verify", existing_user.id)
            db.add(existing_user)
            user_to_send = existing_user
    else:
        user_id = str(uuid.uuid4())
        if EMAIL_VERIFICATION_ENABLED:
            code = await _issue_or_429("verify", user_id)
        new_user = models.User(
            id=user_id,
            name=user_data.name,
            email=user_data.email,
            password_hash=hashed,
            role=safe_role,
            phone=user_data.phone,
            is_approved=new_user_is_approved(),
            created_at=now,
            is_email_verified=not EMAIL_VERIFICATION_ENABLED,
            profile=models.UserProfile(company_logo=user_data.company_logo),
            subscription=models.UserSubscription(
                payment_status="unpaid" if PAYMENT_ENABLED else "paid",
                selected_plan=user_data.selected_plan,
                access_start=None,  # no start date: MySQL rounds 'now' up, which would block an immediate login
                status="active",
            ),
            auth_tokens=models.UserAuthTokens(verification_attempts=0),
        )
        db.add(new_user)
        user_to_send = new_user

    await db.commit()
    await db.refresh(user_to_send)
    
    if EMAIL_VERIFICATION_ENABLED and code:
        background_tasks.add_task(
            send_email,
            user_to_send.email,
            "Verify Your Email Address — SpaceIO CRM",
            get_verification_html(code)
        )

    amount = PLAN_AMOUNTS[user_data.selected_plan]
    next_step, access_token = "verify_email", None
    if not EMAIL_VERIFICATION_ENABLED:
        if PAYMENT_ENABLED:
            next_step = "plans"
        else:
            next_step = "dashboard"
            access_token = await _issue_session(user_to_send, db)

    return {
        "message": "Registration successful! A verification code has been sent to your email." if EMAIL_VERIFICATION_ENABLED else "Registration successful!",
        "user": user_to_send,
        "razorpay_order_id": None,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "amount": amount,
        "currency": "INR",
        "next_step": next_step,
        "access_token": access_token,
    }

def _pay_detail(user: models.User, error: str, message: str = None) -> dict:
    plan = user.selected_plan or "monthly"
    d = {
        "error": error,
        "user_id": user.id,
        "email": user.email,
        "phone": user.phone,
        "name": user.name,
        "razorpay_order_id": None,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "amount": PLAN_AMOUNTS.get(plan, PLAN_AMOUNTS["monthly"]),
        "plan": plan,
    }
    if message:
        d["message"] = message
    return d


def _login_gate(user: models.User) -> None:
    """Every check a sign-in (password or Google) must pass before a session is issued."""
    if EMAIL_VERIFICATION_ENABLED and not user.is_email_verified:
        raise HTTPException(status_code=403, detail="email_unverified")

    # Admin and Sales accounts are not subscription-based: skip all payment / access-period checks.
    needs_subscription = user.role not in ("Admin", "Sales")

    if needs_subscription and PAYMENT_ENABLED and user.payment_status == "unpaid":
        # No Razorpay order here: the client shows the plans/coupon page first and the order is created
        # (create-subscription-order) when the user continues to payment.
        raise HTTPException(status_code=402, detail=_pay_detail(user, "payment_pending"))

    if not user.is_approved:
        raise HTTPException(
            status_code=403,
            detail="Your account registration is pending approval by an administrator. You will be able to log in once approved."
        )

    now = datetime.utcnow()
    if needs_subscription and user.access_start is not None and now < user.access_start:
        raise HTTPException(
            status_code=403,
            detail=f"Your account access period has not started yet (scheduled for {user.access_start})."
        )
    if needs_subscription and PAYMENT_ENABLED and user.access_end is not None and now > user.access_end:
        raise HTTPException(
            status_code=402,
            detail=_pay_detail(user, "access_expired",
                               "Your account access has expired. Please select a plan and complete payment to renew access."),
        )

    if needs_subscription and user.status == "deactivated":
        raise HTTPException(status_code=403, detail="Your account has been deactivated. Please contact an administrator.")


@router.post("/login", response_model=schemas.LoginTokenResponse, dependencies=[Depends(rate_limit("login", 10, 300))])
async def login(credentials: schemas.UserLogin, db: AsyncSession = Depends(get_db)):
    U = models.User
    # Only what the login checks need: subscription is joined, profile (large base64 logo) and OTP/reset tokens are not loaded.
    # The client fetches the profile afterwards with GET /auth/me.
    result = await db.execute(
        select(U).options(load_only(
            U.id, U.name, U.email, U.password_hash, U.role, U.phone, U.is_email_verified,
            U.is_approved, U.token_version,
        ), lazyload(U.profile)).where(U.email == credentials.email)
    )
    user = result.scalars().first()
    # bcrypt is CPU-bound: run it off the event loop so other requests aren't blocked.
    if not user or not await run_in_threadpool(verify_password, credentials.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
        
    _login_gate(user)

    token = await _issue_session(user, db)
    return {"access_token": token, "token_type": "bearer"}

async def _issue_session(user: models.User, db: AsyncSession) -> str:
    """Start a new session: bump token_version so every other device/tab is signed out."""
    user.token_version = (user.token_version or 0) + 1
    db.add(user)
    await db.commit()
    set_cached_token_version(user.id, user.token_version)
    return create_access_token({"sub": user.id, "role": user.role}, token_version=user.token_version)

@router.post("/refresh", response_model=schemas.LoginTokenResponse, dependencies=[Depends(rate_limit("refresh", 60, 300))])
async def refresh_token(
    current_user_id: str = Depends(require_authenticated_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Sliding session: issue a fresh token while the user is active (same token_version, so other devices stay in sync)."""
    row = (await db.execute(
        select(models.User.role, models.User.token_version).where(models.User.id == current_user_id)
    )).first()
    if not row:
        raise HTTPException(status_code=401, detail="Session expired")
    role, token_version = row
    return {
        "access_token": create_access_token({"sub": current_user_id, "role": role}, token_version=token_version or 0),
        "token_type": "bearer",
    }

@router.post("/logout")
async def logout(
    current_user_id: str = Depends(require_authenticated_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Sign out everywhere: invalidates every token issued so far for this account."""
    result = await db.execute(select(models.User).where(models.User.id == current_user_id))
    user = result.scalars().first()
    if user:
        user.token_version = (user.token_version or 0) + 1
        db.add(user)
        await db.commit()
        set_cached_token_version(user.id, user.token_version)
    return {"message": "Signed out on all devices."}

def _discounted_amount(plan: str, discount_percent: int) -> int:
    base = PLAN_AMOUNTS.get(plan, PLAN_AMOUNTS["monthly"])
    return max(0, base * (100 - max(0, min(100, discount_percent))) // 100)


async def _get_valid_coupon(db: AsyncSession, code: str, user_id: str, lock: bool = False) -> models.Coupon:
    """Return the coupon if it is usable by this user, else raise 400."""
    code = code.strip().upper()
    q = select(models.Coupon).where(models.Coupon.code == code)
    if lock:
        q = q.with_for_update()  # serialises concurrent redemptions (max_redemptions / once-per-user)
    coupon = (await db.execute(q)).scalars().first()
    now = datetime.utcnow()
    if coupon and coupon.valid_from and now < coupon.valid_from:
        raise HTTPException(status_code=400, detail="This coupon is not active yet.")
    if coupon and coupon.valid_until and now > coupon.valid_until:
        raise HTTPException(status_code=400, detail="This coupon has expired.")
    if (not coupon or not coupon.is_active
            or (coupon.valid_until and now > coupon.valid_until)
            or (coupon.max_redemptions is not None and coupon.redeemed_count >= coupon.max_redemptions)):
        raise HTTPException(status_code=400, detail="Invalid or expired coupon code.")
    already = await db.execute(
        select(models.CouponRedemption.id).where(
            models.CouponRedemption.code == code, models.CouponRedemption.user_id == user_id
        )
    )
    if already.first():
        raise HTTPException(status_code=400, detail="You have already used this coupon.")
    return coupon


@router.post("/validate-coupon", dependencies=[Depends(rate_limit("validate-coupon", 20, 600))])
async def validate_coupon(payload: schemas.CouponValidateRequest, db: AsyncSession = Depends(get_db)):
    """Check a coupon and report its discount; nothing is redeemed or charged here."""
    user = (await db.execute(select(models.User).where(models.User.id == payload.user_id))).scalars().first()
    if not user or user.role in ("Admin", "Sales"):
        raise HTTPException(status_code=404, detail="User not found.")
    coupon = await _get_valid_coupon(db, payload.code, user.id)
    pct = coupon.discount_percent if coupon.discount_percent is not None else 100
    return {
        "code": coupon.code,
        "discount_percent": pct,
        "is_free": pct >= 100,
        "days": coupon.free_days or (30 if payload.selected_plan == "monthly" else 365),
        "original_amount": PLAN_AMOUNTS[payload.selected_plan],
        "amount": _discounted_amount(payload.selected_plan, pct),
    }


@router.post("/create-subscription-order", dependencies=[Depends(rate_limit("sub-order", 10, 600))])
async def create_subscription_order(payload: schemas.CreateSubscriptionOrderRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(models.User).where(models.User.id == payload.user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
        
    amount = PLAN_AMOUNTS[payload.selected_plan]
    notes = {}
    if payload.coupon_code:
        coupon = await _get_valid_coupon(db, payload.coupon_code, user.id)
        pct = coupon.discount_percent if coupon.discount_percent is not None else 100
        if pct >= 100:
            raise HTTPException(status_code=400, detail="This coupon gives free access; apply it instead of paying.")
        amount = _discounted_amount(payload.selected_plan, pct)
        notes = {"coupon": coupon.code}

    if not razor_client:
        raise HTTPException(
            status_code=500,
            detail="Razorpay payment gateway is not configured on the server."
        )
    try:
        order = await run_in_threadpool(
            razor_client.order.create,
            data={"amount": amount, "currency": "INR", "receipt": user.id, "notes": notes},
        )
        razorpay_order_id = order.get("id")
    except Exception as e:
        logger.error(f"Razorpay Order creation error: {e}")
        raise HTTPException(
            status_code=500,
            detail="Failed to generate payment order. Please try again."
        )

    user.selected_plan = payload.selected_plan
    db.add(user)
    await db.commit()
    
    return {
        "user_id": user.id,
        "email": user.email,
        "name": user.name,
        "phone": user.phone,
        "razorpay_order_id": razorpay_order_id,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "amount": amount,
        "plan": payload.selected_plan
    }

@router.post("/resend-verification", dependencies=[Depends(rate_limit("resend-verification", 5, 600, fail_closed=True))])
async def resend_verification(payload: schemas.PasswordResetRequest, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    """Send a fresh verification OTP to an unverified account (e.g. after a login that returned email_unverified)."""
    # Keyed on the email only (not on whether it exists), so the 429 can't reveal registered emails.
    await check_rate("resend-email", email_key(payload.email), 3, 600, fail_closed=True)
    result = await db.execute(
        select(models.User).options(lazyload(models.User.profile)).where(models.User.email == payload.email)
    )
    user = result.scalars().first()
    if user and not user.is_email_verified:
        code = await issue_otp("verify", user.id)  # None while the 60s cooldown / lockout is active
        if code:
            background_tasks.add_task(
                send_email,
                user.email,
                "Verify Your Email Address — SpaceIO CRM",
                get_verification_html(code)
            )
    # Same response either way so this can't be used to discover registered emails.
    return {"message": "If the email is registered and unverified, a verification code has been sent."}

@router.post("/verify-email", dependencies=[Depends(rate_limit("verify-email", 10, 600, fail_closed=True))])
async def verify_email(payload: schemas.EmailVerifyRequest, db: AsyncSession = Depends(get_db)):
    await check_rate("verify-email-addr", email_key(payload.email), 10, 600, fail_closed=True)
    result = await db.execute(
        select(models.User).options(lazyload(models.User.profile)).where(models.User.email == payload.email)
    )
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=400, detail="Invalid verification code.")

    if not user.is_email_verified:
        # Single-use, 5-minute code; 5 wrong guesses destroys it and locks the user out (429).
        if not await verify_otp("verify", user.id, payload.code):
            raise HTTPException(status_code=400, detail="Invalid or expired verification code. Request a new one if needed.")

        user.is_email_verified = True
        db.add(user)
        await db.commit()
        
    plan = user.selected_plan or "monthly"
    amount = PLAN_AMOUNTS.get(plan, PLAN_AMOUNTS["monthly"])

    next_step, access_token = "plans", None
    if not PAYMENT_ENABLED:
        _grant_access_without_payment(user, datetime.utcnow())
        db.add(user)
        await db.commit()
        next_step = "dashboard"
        access_token = await _issue_session(user, db)

    # Razorpay is NOT called here. The client shows the plans/coupon page next; the order is created
    # (create-subscription-order) when the user continues to payment.
    return {
        "next_step": next_step,
        "access_token": access_token,
        "token_type": "bearer",
        "message": "Email verified successfully!" if not PAYMENT_ENABLED else "Email verified successfully! Choose a plan to continue.",
        "user_id": user.id,
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "plan": plan,
        "razorpay_order_id": None,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "amount": amount,
        "currency": "INR"
    }

@router.post("/verify-payment", response_model=schemas.TokenResponse, dependencies=[Depends(rate_limit("verify-payment", 10, 600))])
async def verify_payment(payload: schemas.PaymentVerifyRequest, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    signature_valid = False
    
    if razor_client:
        try:
            params_dict = {
                'razorpay_order_id': payload.razorpay_order_id,
                'razorpay_payment_id': payload.razorpay_payment_id,
                'razorpay_signature': payload.razorpay_signature
            }
            razor_client.utility.verify_payment_signature(params_dict)
            signature_valid = True
        except Exception as e:
            logger.error(f"Razorpay payment verification failed: {e}")
            
    if not signature_valid:
        raise HTTPException(status_code=400, detail="Invalid payment signature. Payment verification failed.")
        
    # Replay protection: each Razorpay payment / order may be redeemed only once
    dup = await db.execute(
        select(models.SubscriptionPayment.id).where(
            (models.SubscriptionPayment.razorpay_payment_id == payload.razorpay_payment_id)
            | (models.SubscriptionPayment.razorpay_order_id == payload.razorpay_order_id)
        )
    )
    if dup.first():
        raise HTTPException(status_code=400, detail="This payment has already been processed.")

    # Trust Razorpay's record of the order (not the client) for amount / plan / owner
    try:
        order = razor_client.order.fetch(payload.razorpay_order_id)
    except Exception as e:
        logger.error(f"Razorpay order fetch failed: {e}")
        raise HTTPException(status_code=400, detail="Could not verify the payment order.")
    if order.get("receipt") != payload.user_id:
        raise HTTPException(status_code=400, detail="Payment does not belong to this account.")
    order_coupon = None
    coupon_code = ((order.get("notes") or {}).get("coupon") or "").strip().upper()
    if coupon_code:
        order_coupon = await _get_valid_coupon(db, coupon_code, payload.user_id, lock=True)
    pct = (order_coupon.discount_percent if order_coupon and order_coupon.discount_percent is not None else 0)
    verified_plan = next(
        (p for p in PLAN_AMOUNTS if _discounted_amount(p, pct) == order.get("amount")), None
    )
    if not verified_plan:
        raise HTTPException(status_code=400, detail="Unrecognised payment amount.")
    payload.selected_plan = verified_plan
    paid_rupees = (order.get("amount") or 0) / 100.0

    now = datetime.utcnow()
    
    user = None
    if payload.user_id:
        result = await db.execute(select(models.User).where(models.User.id == payload.user_id))
        user = result.scalars().first()
    if not user and payload.email:
        result = await db.execute(select(models.User).where(models.User.email == payload.email))
        user = result.scalars().first()
        
    if not user:
        user_id = payload.user_id or str(uuid.uuid4())
        hashed = hash_password(payload.password) if payload.password else ""
        access_end = now + timedelta(days=30) if payload.selected_plan == "monthly" else now + timedelta(days=365)
        user = models.User(
            id=user_id,
            name=payload.name or "User",
            email=payload.email,
            password_hash=hashed,
            role="Designer",
            phone=payload.phone,
            is_approved=True,
            is_email_verified=True,
            profile=models.UserProfile(company_logo=payload.company_logo),
            subscription=models.UserSubscription(
                payment_status="paid",
                selected_plan=payload.selected_plan or "monthly",
                access_start=now,
                access_end=access_end,
                status="active",
            ),
        )
        db.add(user)
    else:
        user.payment_status = "paid"
        user.status = "active"
        user.is_approved = True
        user.is_email_verified = True
        
        if payload.name:
            user.name = payload.name
        if payload.phone:
            user.phone = payload.phone
        if payload.company_logo:
            user.company_logo = payload.company_logo
        if payload.selected_plan:
            user.selected_plan = payload.selected_plan
            
        start_date = user.access_end if (user.access_end and user.access_end > now) else now
        user.access_start = now
        
        if order_coupon and order_coupon.free_days:
            user.access_end = start_date + timedelta(days=order_coupon.free_days)
        elif user.selected_plan == "monthly":
            user.access_end = start_date + timedelta(days=30)
        else:
            user.access_end = start_date + timedelta(days=365)
            
        db.add(user)
        
    sub_payment = models.SubscriptionPayment(
        id=str(uuid.uuid4()),
        user_id=user.id,
        razorpay_order_id=payload.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_signature=payload.razorpay_signature,
        plan=user.selected_plan,
        amount=paid_rupees,
        access_start=user.access_start,
        access_end=user.access_end
    )
    db.add(sub_payment)
    if order_coupon:
        order_coupon.redeemed_count = (order_coupon.redeemed_count or 0) + 1
        db.add(models.CouponRedemption(id=str(uuid.uuid4()), code=order_coupon.code, user_id=user.id))
    await db.commit()
    await db.refresh(user)
    
    try:
        access_end_str = user.access_end.strftime("%d %B %Y") if user.access_end else "N/A"
        paid_amount = paid_rupees
        email_html = get_payment_confirmation_html(
            user_name=user.name,
            plan=user.selected_plan,
            amount=paid_amount,
            payment_id=payload.razorpay_payment_id,
            order_id=payload.razorpay_order_id,
            access_end_str=access_end_str
        )
        background_tasks.add_task(
            send_email,
            user.email,
            f"Payment Confirmation & Subscription Active - SpaceIO CRM ({user.selected_plan.capitalize()} Plan)",
            email_html
        )
    except Exception as email_err:
        logger.error(f"Error scheduling payment confirmation email: {email_err}")
    
    token = await _issue_session(user, db)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": user
    }

@router.post("/redeem-coupon", response_model=schemas.TokenResponse, dependencies=[Depends(rate_limit("redeem-coupon", 10, 600))])
async def redeem_coupon(payload: schemas.CouponRedeemRequest, db: AsyncSession = Depends(get_db)):
    """Grant free access (all features) for the coupon's free_days. Used from the payment-pending /
    access-expired screen, where the caller holds the user_id returned by a correct-password login."""
    code = payload.code.strip().upper()

    user = (await db.execute(select(models.User).where(models.User.id == payload.user_id))).scalars().first()
    if not user or user.role in ("Admin", "Sales"):
        raise HTTPException(status_code=404, detail="User not found.")

    now = datetime.utcnow()
    coupon = await _get_valid_coupon(db, code, user.id, lock=True)
    if (coupon.discount_percent if coupon.discount_percent is not None else 100) < 100:
        raise HTTPException(status_code=400, detail="This coupon is a discount; continue to payment to use it.")

    start_date = user.access_end if (user.access_end and user.access_end > now) else now
    user.payment_status = "paid"
    user.status = "active"
    user.is_approved = True
    user.access_start = now
    user.access_end = start_date + timedelta(days=coupon.free_days or 60)

    coupon.redeemed_count = (coupon.redeemed_count or 0) + 1
    redemption_id = str(uuid.uuid4())
    db.add(models.CouponRedemption(id=redemption_id, code=code, user_id=user.id))
    # Shows up in the user's payment history as a zero-amount entry
    db.add(models.SubscriptionPayment(
        id=str(uuid.uuid4()),
        user_id=user.id,
        razorpay_order_id=None,
        razorpay_payment_id=f"COUPON-{code}-{redemption_id[:8]}",
        razorpay_signature=None,
        plan=user.selected_plan,
        amount=0.0,
        access_start=user.access_start,
        access_end=user.access_end,
    ))
    db.add(user)
    await db.commit()
    await db.refresh(user)
    clear_cached_token_version(user.id)  # drop any cached "blocked" state

    token = await _issue_session(user, db)
    return {"access_token": token, "token_type": "bearer", "user": user}

@router.post("/forgot-password", dependencies=[Depends(rate_limit("forgot-password", 5, 600, fail_closed=True))])
async def forgot_password(payload: schemas.PasswordResetRequest, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    await check_rate("forgot-email", email_key(payload.email), 3, 600, fail_closed=True)
    result = await db.execute(
        select(models.User).options(lazyload(models.User.profile)).where(models.User.email == payload.email)
    )
    user = result.scalars().first()

    if user:
        code = await issue_otp("reset", user.id)  # None while the 60s cooldown / lockout is active
        if code:
            background_tasks.add_task(
                send_email,
                user.email,
                "Password Reset Code — SpaceIO CRM",
                get_reset_password_html(code)
            )

    return {"message": "If the email is registered, a password reset code has been sent."}

@router.post("/reset-password", dependencies=[Depends(rate_limit("reset-password", 10, 600, fail_closed=True))])
async def reset_password(payload: schemas.PasswordResetConfirm, db: AsyncSession = Depends(get_db)):
    await check_rate("reset-email", email_key(payload.email), 10, 600, fail_closed=True)
    result = await db.execute(
        select(models.User).options(lazyload(models.User.profile)).where(models.User.email == payload.email)
    )
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or incorrect reset code.")

    if not await verify_otp("reset", user.id, payload.token):
        raise HTTPException(status_code=400, detail="Invalid, incorrect or expired reset code.")

    user.password_hash = hash_password(payload.new_password)
    user.token_version = (user.token_version or 0) + 1  # sign out all sessions after a password reset
    db.add(user)
    await db.commit()
    clear_cached_token_version(user.id)
    
    return {"message": "Password reset successful! You can now log in with your new password."}


# ---------------------------------------------------------------------------
# Google sign-in / sign-up
# ---------------------------------------------------------------------------
@router.post("/google", response_model=schemas.FlowResponse, dependencies=[Depends(rate_limit("google-auth", 20, 300))])
async def google_auth(payload: schemas.GoogleAuthRequest, db: AsyncSession = Depends(get_db)):
    """Sign in or sign up with a Google ID token (from Google Identity Services on the client).

    Google has already verified the email, so no OTP is needed. An existing account with the same
    email is signed in; a new one is created. Payment/plan rules then follow PAYMENT_ENABLED.
    """
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured on the server.")
    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests
        info = await run_in_threadpool(
            google_id_token.verify_oauth2_token, payload.credential, google_requests.Request(), GOOGLE_CLIENT_ID
        )
    except Exception as e:
        logger.warning(f"Google token verification failed: {e}")
        raise HTTPException(status_code=401, detail="Google sign-in failed. Please try again.")

    email = (info.get("email") or "").strip()
    sub = info.get("sub")
    if not email or not sub or not info.get("email_verified"):
        raise HTTPException(status_code=401, detail="Your Google account email is not verified.")

    user = (await db.execute(
        select(models.User).where(func.lower(models.User.email) == email.lower())
    )).scalars().first()

    now = datetime.utcnow()
    if user:
        if user.google_id and user.google_id != sub:
            raise HTTPException(status_code=401, detail="This email is linked to a different Google account.")
        changed = False
        if not user.google_id:
            user.google_id = sub
            changed = True
        if not user.is_email_verified:
            user.is_email_verified = True  # Google confirmed ownership of the address
            changed = True
        if changed:
            db.add(user)
            await db.commit()
        _login_gate(user)  # same 402 / 403 rules as a password login
        token = await _issue_session(user, db)
        return {"next_step": "dashboard", "user_id": user.id, "name": user.name, "email": user.email,
                "phone": user.phone, "plan": user.selected_plan, "access_token": token}

    name = (info.get("name") or email.split("@")[0])[:50]
    user = models.User(
        id=str(uuid.uuid4()),
        name=name,
        email=email,
        # Random unusable password: the user can set one later with "Forgot password".
        password_hash=await run_in_threadpool(hash_password, secrets.token_urlsafe(32)),
        role="Designer",
        phone=None,
        is_approved=new_user_is_approved(),
        created_at=now,
        is_email_verified=True,
        auth_provider="google",
        google_id=sub,
        profile=models.UserProfile(),
        subscription=models.UserSubscription(
            payment_status="unpaid" if PAYMENT_ENABLED else "paid",
            selected_plan="monthly",
            access_start=None,  # no start date: MySQL rounds 'now' up, which would block an immediate login
            status="active",
        ),
        auth_tokens=models.UserAuthTokens(verification_attempts=0),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    out = {"next_step": "plans", "user_id": user.id, "name": user.name, "email": user.email,
           "phone": user.phone, "plan": "monthly", "access_token": None}
    if not PAYMENT_ENABLED:
        out["next_step"] = "dashboard"
        out["access_token"] = await _issue_session(user, db)
    return out


# ---------------------------------------------------------------------------
# Plans page: open coupons the user can pick from
# ---------------------------------------------------------------------------
@router.get("/available-coupons", dependencies=[Depends(rate_limit("available-coupons", 30, 600))])
async def available_coupons(user_id: str, db: AsyncSession = Depends(get_db)):
    """Public coupons (is_public) this user can still use. Private codes are never listed."""
    user = (await db.execute(
        select(models.User.id, models.User.role).where(models.User.id == user_id)
    )).first()
    if not user or user[1] in ("Admin", "Sales"):
        raise HTTPException(status_code=404, detail="User not found.")
    C, R = models.Coupon, models.CouponRedemption
    now = datetime.utcnow()
    rows = (await db.execute(
        select(C).where(
            C.is_public.is_(True),
            C.is_active.is_(True),
            or_(C.valid_from.is_(None), C.valid_from <= now),
            or_(C.valid_until.is_(None), C.valid_until >= now),
            or_(C.max_redemptions.is_(None), C.redeemed_count < C.max_redemptions),
            ~exists().where(R.code == C.code, R.user_id == user_id),
        ).order_by(C.created_at.desc())
    )).scalars().all()
    out = []
    for c in rows:
        pct = c.discount_percent if c.discount_percent is not None else 100
        out.append({
            "code": c.code,
            "discount_percent": pct,
            "is_free": pct >= 100,
            "free_days": c.free_days,
            "valid_until": c.valid_until,
            "description": (f"{c.free_days} days free access" if pct >= 100 else f"{pct}% off your plan"),
        })
    return out


# ---------------------------------------------------------------------------
# First-login company setup popup finished or skipped -> welcome email (once)
# ---------------------------------------------------------------------------
@router.post("/onboarding/complete", response_model=schemas.UserResponse)
async def onboarding_complete(
    payload: schemas.OnboardingComplete,
    background_tasks: BackgroundTasks,
    current_user_id: str = Depends(require_authenticated_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Called by the dashboard popup (Save and finish or Skip now). Sends the welcome mail once."""
    user = (await db.execute(select(models.User).where(models.User.id == current_user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.onboarding_done = True
    send_welcome = not user.welcome_sent
    if send_welcome:
        user.welcome_sent = True
    db.add(user)
    await db.commit()
    await db.refresh(user)
    if send_welcome:
        first = (user.name or "there").split(" ")[0]
        background_tasks.add_task(send_email, user.email, f"Welcome to SpaceIO, {first}", get_welcome_html(user.name))
    return user
