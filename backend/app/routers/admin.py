"""Server-rendered admin panel mounted at /back."""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models, serialize
from ..database import get_db
from ..security import hash_password, verify_password

router = APIRouter(prefix="/back", tags=["admin"], include_in_schema=False)

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

SESSION_USER_KEY = "admin_user_id"
SESSION_CSRF_KEY = "csrf_token"
SESSION_PWFP_KEY = "admin_pw_fingerprint"


# ── auth helpers ─────────────────────────────────────────────────────────────


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF_KEY] = token
    return token


def check_csrf(request: Request, submitted: str) -> None:
    expected = request.session.get(SESSION_CSRF_KEY, "")
    if not expected or not secrets.compare_digest(expected, submitted or ""):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or expired form token")


def _pw_fingerprint(user: models.AdminUser) -> str:
    """Binds a session to the password hash it was created under.

    When the password changes, the hash changes, so every previously issued
    session stops matching and is logged out on its next request.
    """
    return hashlib.sha256(user.password_hash.encode("utf-8")).hexdigest()


def current_admin(request: Request, db: Session = Depends(get_db)) -> models.AdminUser:
    """Redirects to the login page instead of returning a bare 401."""
    user_id = request.session.get(SESSION_USER_KEY)
    user = db.get(models.AdminUser, user_id) if user_id else None
    fingerprint_ok = (
        user is not None
        and request.session.get(SESSION_PWFP_KEY) == _pw_fingerprint(user)
    )
    if not fingerprint_ok:
        request.session.pop(SESSION_USER_KEY, None)
        request.session.pop(SESSION_PWFP_KEY, None)
        raise HTTPException(
            status.HTTP_303_SEE_OTHER, headers={"Location": "/back/login"}
        )
    return user


def render(request: Request, template: str, admin: models.AdminUser, **context) -> HTMLResponse:
    # Always supply profile so accent color is applied to the CMS chrome
    if "profile" not in context:
        db = context.get("db")
        if not db and hasattr(request.state, "db"):
            db = request.state.db
        if db:
            context["profile"] = serialize.get_profile(db)
        else:
            from ..database import SessionLocal
            with SessionLocal() as s:
                context["profile"] = serialize.get_profile(s)
    return templates.TemplateResponse(
        request,
        template,
        {
            "admin": admin,
            # Drives the nav highlight: "dashboard.html" -> "dashboard".
            "active": template.removesuffix(".html"),
            "csrf": csrf_token(request),
            "flash": request.query_params.get("ok"),
            "error": request.query_params.get("error"),
            **context,
        },
    )


def back_to(path: str, ok: str | None = None) -> RedirectResponse:
    url = f"/back{path}" + (f"?ok={ok}" if ok else "")
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


# ── login ────────────────────────────────────────────────────────────────────


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if request.session.get(SESSION_USER_KEY):
        return RedirectResponse("/back", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"csrf": csrf_token(request), "error": request.query_params.get("error")},
    )


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    user = db.scalar(select(models.AdminUser).where(models.AdminUser.username == username))
    if user is None or not verify_password(password, user.password_hash):
        return RedirectResponse(
            "/back/login?error=Incorrect+username+or+password",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    # New session id material on privilege change, to blunt session fixation.
    request.session.clear()
    request.session[SESSION_USER_KEY] = user.id
    request.session[SESSION_CSRF_KEY] = secrets.token_urlsafe(32)
    request.session[SESSION_PWFP_KEY] = _pw_fingerprint(user)
    return RedirectResponse("/back", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/back/login", status_code=status.HTTP_303_SEE_OTHER)


# ── dashboard ────────────────────────────────────────────────────────────────


@router.get("", response_class=HTMLResponse)
def dashboard(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    counts = {
        "about": db.query(models.AboutSection).count(),
        "interests": db.query(models.Interest).count(),
        "education": db.query(models.Education).count(),
        "content": db.query(models.ContentItem).count(),
        "published": db.query(models.ContentItem)
        .filter(models.ContentItem.is_published.is_(True))
        .count(),
    }
    return render(request, "dashboard.html", admin, counts=counts)


# ── profile + about lead ─────────────────────────────────────────────────────


@router.get("/profile", response_class=HTMLResponse)
def profile_form(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    return render(request, "profile.html", admin, profile=serialize.get_profile(db))


@router.post("/profile")
def profile_save(
    request: Request,
    name: str = Form(""),
    short_name: str = Form(""),
    kicker: str = Form(""),
    role: str = Form(""),
    location: str = Form(""),
    bio: str = Form(""),
    photo: str = Form(""),
    photo_alt: str = Form(""),
    resume: str = Form(""),
    accent_color: str = Form("#f0883e"),
    about_lead: str = Form(""),
    photo_file: UploadFile | None = File(None),
    resume_file: UploadFile | None = File(None),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    profile = serialize.get_profile(db)

    # Handle file upload if provided
    if photo_file and photo_file.filename:
        filename = Path(photo_file.filename).name
        ext = Path(filename).suffix.lower()
        if ext in [".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif"]:
            # Destination 1: backend/app/static/uploads
            backend_uploads = Path(__file__).resolve().parent.parent / "static" / "uploads"
            backend_uploads.mkdir(parents=True, exist_ok=True)
            safe_name = f"profile{ext}"
            target_backend = backend_uploads / safe_name
            with open(target_backend, "wb") as f:
                shutil.copyfileobj(photo_file.file, f)

            # Destination 2: frontend/public/assets
            frontend_assets = (
                Path(__file__).resolve().parent.parent.parent.parent
                / "frontend"
                / "public"
                / "assets"
            )
            try:
                frontend_assets.mkdir(parents=True, exist_ok=True)
                shutil.copy(target_backend, frontend_assets / safe_name)
            except Exception as e:
                print(f"[cms] Warning: could not copy photo to frontend assets: {e}")

            photo = f"assets/{safe_name}"

    # Handle CV / resume upload if provided
    if resume_file and resume_file.filename:
        filename = Path(resume_file.filename).name
        ext = Path(filename).suffix.lower()
        if ext in [".pdf", ".doc", ".docx"]:
            frontend_assets = (
                Path(__file__).resolve().parent.parent.parent.parent
                / "frontend"
                / "public"
                / "assets"
            )
            frontend_assets.mkdir(parents=True, exist_ok=True)
            safe_name = f"cv{ext}"
            target_file = frontend_assets / safe_name
            with open(target_file, "wb") as f:
                shutil.copyfileobj(resume_file.file, f)

            resume = f"assets/{safe_name}"

    profile.name = name.strip()
    profile.short_name = short_name.strip()
    profile.kicker = kicker.strip()
    profile.role = role.strip()
    profile.location = location.strip()
    profile.bio = bio.strip()
    if photo.strip():
        profile.photo = photo.strip()
    profile.photo_alt = photo_alt.strip()
    if resume.strip():
        profile.resume = resume.strip()
    if accent_color.strip():
        profile.accent_color = accent_color.strip()
    profile.about_lead = about_lead.strip()
    db.commit()
    update_local_snapshot(db)
    return back_to("/profile", "Profile saved")


# ── about sections + interests ───────────────────────────────────────────────


@router.get("/about", response_class=HTMLResponse)
def about_page(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    sections = db.scalars(
        select(models.AboutSection).order_by(
            models.AboutSection.sort_order, models.AboutSection.id
        )
    ).all()
    interests = db.scalars(
        select(models.Interest).order_by(models.Interest.sort_order, models.Interest.id)
    ).all()
    return render(request, "about.html", admin, sections=sections, interests=interests)


@router.post("/about/sections")
def about_section_create(
    request: Request,
    heading: str = Form(...),
    body: str = Form(""),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    db.add(models.AboutSection(heading=heading.strip(), body=body, sort_order=sort_order))
    db.commit()
    return back_to("/about", "Section added")


@router.post("/about/sections/{section_id}")
def about_section_update(
    section_id: int,
    request: Request,
    heading: str = Form(...),
    body: str = Form(""),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    section = db.get(models.AboutSection, section_id)
    if section is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Section not found")
    section.heading = heading.strip()
    section.body = body
    section.sort_order = sort_order
    db.commit()
    return back_to("/about", "Section updated")


@router.post("/about/sections/{section_id}/delete")
def about_section_delete(
    section_id: int,
    request: Request,
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    section = db.get(models.AboutSection, section_id)
    if section is not None:
        db.delete(section)
        db.commit()
    return back_to("/about", "Section deleted")


@router.post("/about/interests")
def interests_save(
    request: Request,
    interests: str = Form(""),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    """One interest per line. Replaces the whole list, which keeps ordering simple."""
    check_csrf(request, csrf)
    labels = [line.strip() for line in interests.splitlines() if line.strip()]
    db.query(models.Interest).delete()
    for order, label in enumerate(labels):
        db.add(models.Interest(label=label, sort_order=order))
    db.commit()
    return back_to("/about", "Interests saved")


# ── education ────────────────────────────────────────────────────────────────


@router.get("/education", response_class=HTMLResponse)
def education_page(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(models.Education).order_by(models.Education.sort_order, models.Education.id)
    ).all()
    return render(request, "education.html", admin, rows=rows)


@router.post("/education")
def education_create(
    request: Request,
    degree: str = Form(...),
    school: str = Form(""),
    note: str = Form(""),
    year: str = Form(""),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    db.add(
        models.Education(
            degree=degree.strip(),
            school=school.strip(),
            note=note.strip(),
            year=year.strip(),
            sort_order=sort_order,
        )
    )
    db.commit()
    return back_to("/education", "Qualification added")


@router.post("/education/{row_id}")
def education_update(
    row_id: int,
    request: Request,
    degree: str = Form(...),
    school: str = Form(""),
    note: str = Form(""),
    year: str = Form(""),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    row = db.get(models.Education, row_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Qualification not found")
    row.degree = degree.strip()
    row.school = school.strip()
    row.note = note.strip()
    row.year = year.strip()
    row.sort_order = sort_order
    db.commit()
    return back_to("/education", "Qualification updated")


@router.post("/education/{row_id}/delete")
def education_delete(
    row_id: int,
    request: Request,
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    row = db.get(models.Education, row_id)
    if row is not None:
        db.delete(row)
        db.commit()
    return back_to("/education", "Qualification deleted")


# ── content ──────────────────────────────────────────────────────────────────


@router.get("/content", response_class=HTMLResponse)
def content_page(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    rows = db.scalars(
        select(models.ContentItem).order_by(
            models.ContentItem.featured.desc(),
            models.ContentItem.sort_order,
            models.ContentItem.id.desc(),
        )
    ).all()
    return render(request, "content.html", admin, rows=rows, platforms=models.PLATFORMS)


def _apply_content_fields(row: models.ContentItem, **f) -> None:
    row.platform = f["platform"]
    row.title = f["title"].strip()
    row.description = f["description"].strip()
    row.url = f["url"].strip()
    row.thumbnail = f["thumbnail"].strip()
    row.published_at = f["published_at"].strip()
    row.tags = f["tags"].strip()
    row.featured = f["featured"]
    row.is_published = f["is_published"]
    row.sort_order = f["sort_order"]
    # Derived, not user-entered: keeps the embed working even if someone pastes
    # a share link with tracking params on it.
    row.video_id = serialize.extract_youtube_id(row.url) if row.platform == "youtube" else ""


@router.post("/content")
def content_create(
    request: Request,
    platform: str = Form("youtube"),
    title: str = Form(...),
    description: str = Form(""),
    url: str = Form(""),
    thumbnail: str = Form(""),
    published_at: str = Form(""),
    tags: str = Form(""),
    featured: bool = Form(False),
    is_published: bool = Form(False),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    row = models.ContentItem()
    _apply_content_fields(
        row,
        platform=platform,
        title=title,
        description=description,
        url=url,
        thumbnail=thumbnail,
        published_at=published_at,
        tags=tags,
        featured=featured,
        is_published=is_published,
        sort_order=sort_order,
    )
    db.add(row)
    db.commit()
    return back_to("/content", "Content added")


@router.post("/content/{row_id}")
def content_update(
    row_id: int,
    request: Request,
    platform: str = Form("youtube"),
    title: str = Form(...),
    description: str = Form(""),
    url: str = Form(""),
    thumbnail: str = Form(""),
    published_at: str = Form(""),
    tags: str = Form(""),
    featured: bool = Form(False),
    is_published: bool = Form(False),
    sort_order: int = Form(0),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    row = db.get(models.ContentItem, row_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Content item not found")
    _apply_content_fields(
        row,
        platform=platform,
        title=title,
        description=description,
        url=url,
        thumbnail=thumbnail,
        published_at=published_at,
        tags=tags,
        featured=featured,
        is_published=is_published,
        sort_order=sort_order,
    )
    db.commit()
    return back_to("/content", "Content updated")


@router.post("/content/{row_id}/delete")
def content_delete(
    row_id: int,
    request: Request,
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    row = db.get(models.ContentItem, row_id)
    if row is not None:
        db.delete(row)
        db.commit()
    return back_to("/content", "Content deleted")


# ── account ──────────────────────────────────────────────────────────────────


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request, admin: models.AdminUser = Depends(current_admin)):
    return render(request, "account.html", admin)


@router.post("/account/password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    if not verify_password(current_password, admin.password_hash):
        return RedirectResponse(
            "/back/account?error=Current+password+is+wrong",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if new_password != confirm_password:
        return RedirectResponse(
            "/back/account?error=New+passwords+do+not+match",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if len(new_password) < 10:
        return RedirectResponse(
            "/back/account?error=Use+at+least+10+characters",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    admin.password_hash = hash_password(new_password)
    db.commit()
    # A password change invalidates every session, including this one: send
    # the admin back to the login screen to sign in with the new password.
    request.session.clear()
    return RedirectResponse("/back/login", status_code=status.HTTP_303_SEE_OTHER)


# ── automatic snapshot & GitHub publish ──────────────────────────────────────


def update_local_snapshot(db: Session) -> None:
    """Updates frontend/src/data/cms-snapshot.json immediately whenever an admin edits content."""
    try:
        root_dir = Path(__file__).resolve().parent.parent.parent.parent
        snapshot_file = root_dir / "frontend" / "src" / "data" / "cms-snapshot.json"
        payload = serialize.site_out(db).model_dump(by_alias=True)
        snapshot_file.parent.mkdir(parents=True, exist_ok=True)
        with open(snapshot_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        print(f"[cms] Warning: failed to auto-update snapshot: {e}")


@router.post("/publish")
def publish_to_github(
    request: Request,
    csrf: str = Form(""),
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    update_local_snapshot(db)

    root_dir = Path(__file__).resolve().parent.parent.parent.parent
    try:
        # 1. Commit changes
        subprocess.run(["git", "add", "-A"], cwd=root_dir, check=True)
        # Check if there are changes to commit
        # check=False on purpose: a non-zero exit here means "staged changes
        # exist", which is the normal signal we branch on below.
        diff_check = subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=root_dir, check=False
        )
        if diff_check.returncode != 0:
            subprocess.run(
                ["git", "commit", "-m", "Content update from CMS admin panel"],
                cwd=root_dir,
                check=True,
            )

        # 2. Push to current branch and main
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        # check=False on purpose: a failed feature-branch push must not abort
        # the deploy, because the main push below is what triggers Pages.
        _push_feat = subprocess.run(
            ["git", "push", "origin", "feat/content-backend"],
            cwd=root_dir,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        # The Pages deploy workflow only builds from main, so the current
        # branch's HEAD must land on origin/main. Pushing the local `main`
        # branch would ship whatever stale checkout it has.
        push_main = subprocess.run(
            ["git", "push", "origin", "HEAD:main"],
            cwd=root_dir,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

        # The main push is the one that triggers the deploy, so a failure
        # there must surface even if the feature-branch push succeeded.
        if push_main.returncode != 0:
            err_msg = push_main.stderr.strip() or "Git push failed"
            if "could not read Username" in err_msg or "Authentication failed" in err_msg:
                err_msg = (
                    "Git credentials not stored on server. "
                    "Run 'git push' in terminal once to save GitHub credentials."
                )
            return RedirectResponse(
                f"/back?error={urllib.parse.quote_plus(err_msg)}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

        referer = request.headers.get("referer", "")
        path = urllib.parse.urlparse(referer).path
        target = path.removeprefix("/back") or "/"
        return back_to(target, "Published to GitHub Pages successfully!")
    except Exception as e:
        return RedirectResponse(
            f"/back?error=Publish+failed:+{str(e)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

