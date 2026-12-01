import { FormEvent, useEffect, useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import ThemeToggle from "../components/ThemeToggle";
import { ApiError, login } from "../lib/api";
import { useAuth } from "../store/auth";

type BtnState = "idle" | "loading" | "error" | "success" | "locked";

function formatLock(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m <= 0) return `${r} ثانیه`;
  if (r === 0) return `${m} دقیقه`;
  return `${m} دقیقه و ${r} ثانیه`;
}

export default function LoginPage() {
  const token = useAuth((s) => s.token);
  const setToken = useAuth((s) => s.setToken);
  const nav = useNavigate();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [btnState, setBtnState] = useState<BtnState>("idle");
  const [lockUntil, setLockUntil] = useState(0);
  const [now, setNow] = useState(() => Date.now());

  const lockLeft = Math.max(0, Math.ceil((lockUntil - now) / 1000));
  const locked = lockLeft > 0;

  useEffect(() => {
    if (!locked) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [locked]);

  useEffect(() => {
    if (locked && btnState !== "locked") setBtnState("locked");
    if (!locked && btnState === "locked") setBtnState("idle");
  }, [locked, btnState]);

  if (token) return <Navigate to="/" replace />;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (locked || btnState === "loading" || btnState === "success") return;
    setBtnState("loading");
    setError("");
    try {
      const res = await login(username, password);
      setBtnState("success");
      setToken(res.access_token);
      nav("/");
    } catch (err) {
      if (err instanceof ApiError && (err.status === 429 || err.code === "LOGIN_LOCKED")) {
        const sec = Math.max(1, err.retryAfter || 60);
        setLockUntil(Date.now() + sec * 1000);
        setError(err.message || "ورود موقتاً قفل شد");
        setBtnState("locked");
        return;
      }
      setError(err instanceof Error ? err.message : "خطا در ورود");
      setBtnState("error");
      window.setTimeout(() => setBtnState("idle"), 700);
    }
  }

  const btnLabel =
    btnState === "loading"
      ? "در حال ورود…"
      : btnState === "success"
        ? "وارد شدید"
        : locked
          ? `قفل — ${formatLock(lockLeft)}`
          : btnState === "error"
            ? "تلاش مجدد"
            : "ورود";

  const formDisabled =
    locked || btnState === "loading" || btnState === "success";

  return (
    <div className="login-page">
      <ThemeToggle className="login-theme" />
      <form className="login-card" onSubmit={onSubmit}>
        <div className="login-brand-wrap">
          <h1 className="login-brand">Astra</h1>
          <p className="login-brand-sub">پنل فروش کانفیگ</p>
        </div>
        <div className="field">
          <label>نام کاربری</label>
          <input
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            autoFocus
            placeholder="نام کاربری"
            disabled={formDisabled}
          />
        </div>
        <div className="field">
          <label>رمز عبور</label>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            placeholder="رمز عبور"
            disabled={formDisabled}
          />
        </div>
        {error && <div className="error login-error">{error}</div>}
        {locked && (
          <div className="login-lock-hint">
            به‌خاطر تلاش‌های ناموفق، ورود تا {formatLock(lockLeft)} قفل است.
          </div>
        )}
        <button
          type="submit"
          className={`btn login-submit is-${locked ? "locked" : btnState}`}
          disabled={formDisabled}
        >
          {btnLabel}
        </button>
      </form>
    </div>
  );
}
