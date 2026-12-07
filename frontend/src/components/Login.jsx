import React, { useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { authService } from "../services/api";
import useAutoDismiss from "../hooks/useAutoDismiss";
import safeReturnPath from "../utils/safeReturnPath";
import AuthFrame from "./AuthFrame";

export default function Login() {
  const navigate = useNavigate();
  const location = useLocation();
  const [form, setForm] = useState({ service_number: "", password: "" });
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [totpStep, setTotpStep] = useState(null);
  const [totpCode, setTotpCode] = useState("");
  const [emailOtpStep, setEmailOtpStep] = useState(null);
  const [emailOtpCode, setEmailOtpCode] = useState("");
  useAutoDismiss(error, setError);

  const challengeActive = Boolean(totpStep || emailOtpStep);

  const handleChange = (e) =>
    setForm((f) => ({ ...f, [e.target.name]: e.target.value }));

  const handleTotpChange = (e) => {
    setTotpCode(e.target.value.replace(/\D/g, "").slice(0, 6));
    setError("");
  };

  const handleEmailOtpChange = (e) => {
    setEmailOtpCode(e.target.value.replace(/\D/g, "").slice(0, 8));
    setError("");
  };

  const navigateAfterAuth = (data) => {
    const user = data.user;
    const destination = safeReturnPath(location.state?.from);
    if (user?.must_change_password || data.mustChangePassword) {
      navigate("/dashboard/change-password", { state: { from: destination } });
    } else if (data.totpSetupRequired) {
      navigate("/dashboard/authenticator", { state: { from: destination } });
    } else {
      navigate(destination || "/dashboard", { replace: true });
    }
  };

  const handleTotpSubmit = async (e) => {
    e.preventDefault();
    if (!totpStep?.challenge_id) {
      setError("Sign in again to request a new authenticator challenge.");
      return;
    }
    if (totpCode.length !== 6) {
      setError("Enter the 6-digit code from Google Authenticator.");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const res = await authService.verifyTotpLogin(totpStep.challenge_id, totpCode);
      navigateAfterAuth(res.data);
    } catch (err) {
      setError(
        err.response?.data?.detail ||
          "Authenticator verification failed."
      );
    } finally {
      setLoading(false);
    }
  };

  const handleEmailOtpSubmit = async (e) => {
    e.preventDefault();
    if (!emailOtpStep?.challenge_id) {
      setError("Sign in again to request a new email verification code.");
      return;
    }
    if (emailOtpCode.length < 6) {
      setError("Enter the verification code sent to your email.");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const res = await authService.verifyEmailOtpLogin(emailOtpStep.challenge_id, emailOtpCode);
      navigateAfterAuth(res.data);
    } catch (err) {
      setError(
        err.response?.data?.detail ||
          "Email verification failed."
      );
    } finally {
      setLoading(false);
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setTotpStep(null);
    setTotpCode("");
    setEmailOtpStep(null);
    setEmailOtpCode("");
    setLoading(true);
    try {
      const res = await authService.login(form.service_number, form.password);
      if (res.data.totpSetupRequired) {
        navigateAfterAuth(res.data);
        return;
      }
      if (res.data.requiresTotp && res.data.totpChallenge) {
        setTotpStep(res.data.totpChallenge);
        return;
      }
      if (res.data.requiresEmailOtp && res.data.emailOtpChallenge) {
        setEmailOtpStep(res.data.emailOtpChallenge);
        return;
      }
      navigateAfterAuth(res.data);
    } catch (err) {
      setError(
        err.response?.data?.detail ||
          err.response?.data?.non_field_errors?.[0] ||
          "Login failed. Check your credentials."
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <AuthFrame subtitle="Military Police Investigation Management System">
      {error && (
        <div className="mb-3 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
          {error}
        </div>
      )}

      <form
        onSubmit={emailOtpStep ? handleEmailOtpSubmit : totpStep ? handleTotpSubmit : handleSubmit}
        className="space-y-3 sm:space-y-4"
      >
          <div>
            <label className="mb-1.5 block font-serif text-base font-bold text-black sm:text-lg">
              *Username:
            </label>
            <input
              type="text"
              name="service_number"
              value={form.service_number}
              onChange={handleChange}
              required
              disabled={challengeActive}
              className="w-full rounded-md border border-slate-400 bg-white px-3 py-2.5 text-center text-base text-slate-900 placeholder-slate-500 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-200 disabled:bg-slate-100"
              placeholder="*Enter Your Service Number"
            />
          </div>

          <div>
            <label className="mb-1.5 block font-serif text-base font-bold text-black sm:text-lg">
              *Password:
            </label>
            <div className="relative">
              <input
                type={showPassword ? "text" : "password"}
                name="password"
                value={form.password}
                onChange={handleChange}
                required
                disabled={challengeActive}
                className="w-full rounded-md border border-slate-400 bg-white px-3 py-2.5 pr-11 text-center text-base text-slate-900 placeholder-slate-500 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-200 disabled:bg-slate-100"
                placeholder="*Enter your Password"
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                className="absolute inset-y-0 right-0 flex items-center pr-3 text-slate-500 transition-colors hover:text-slate-900"
                tabIndex={-1}
                aria-label={showPassword ? "Hide password" : "Show password"}
              >
                {showPassword ? (
                  /* Eye-off icon */
                  <svg className="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.8}>
                    <path strokeLinecap="round" strokeLinejoin="round" d="M13.875 18.825A10.05 10.05 0 0112 19c-5 0-9-4-9-7a9.77 9.77 0 012.168-3.168m2.336-1.868A9.956 9.956 0 0112 5c5 0 9 4 9 7a9.956 9.956 0 01-1.504 2.496M9.88 9.88A3 3 0 0114.12 14.12M3 3l18 18" />
                  </svg>
                ) : (
                  /* Eye icon */
                  <svg className="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.8}>
                    <path strokeLinecap="round" strokeLinejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
                    <path strokeLinecap="round" strokeLinejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.477 0 8.268 2.943 9.542 7-1.274 4.057-5.065 7-9.542 7-4.477 0-8.268-2.943-9.542-7z" />
                  </svg>
                )}
              </button>
            </div>
          </div>

          {totpStep && (
            <div className="rounded-lg border border-blue-200 bg-blue-50 p-3">
              <label className="mb-1.5 block text-sm font-semibold text-blue-900">
                Google Authenticator Code
              </label>
              <input
                type="text"
                inputMode="numeric"
                pattern="[0-9]*"
                value={totpCode}
                onChange={handleTotpChange}
                autoFocus
                required
                className="w-full rounded-lg border border-blue-300 bg-white px-3 py-2.5 text-center text-xl font-bold tracking-[0.3em] text-slate-950 outline-none focus:ring-2 focus:ring-blue-300"
                placeholder="000000"
              />
              <button
                type="button"
                onClick={() => {
                  setTotpStep(null);
                  setTotpCode("");
                  setEmailOtpStep(null);
                  setEmailOtpCode("");
                }}
                className="mt-2 text-xs font-semibold text-blue-700 hover:text-blue-900"
              >
                Use different credentials
              </button>
            </div>
          )}

          {emailOtpStep && (
            <div className="rounded-lg border border-emerald-200 bg-emerald-50 p-3">
              <label className="mb-1.5 block text-sm font-semibold text-emerald-900">
                Email Verification Code
              </label>
              <p className="mb-2 text-xs text-emerald-800">
                We sent a login code to {emailOtpStep.sent_to || "your email"}.
              </p>
              <input
                type="text"
                inputMode="numeric"
                pattern="[0-9]*"
                value={emailOtpCode}
                onChange={handleEmailOtpChange}
                autoFocus
                required
                className="w-full rounded-lg border border-emerald-300 bg-white px-3 py-2.5 text-center text-xl font-bold tracking-[0.3em] text-slate-950 outline-none focus:ring-2 focus:ring-emerald-300"
                placeholder="000000"
              />
              <button
                type="button"
                onClick={() => {
                  setTotpStep(null);
                  setTotpCode("");
                  setEmailOtpStep(null);
                  setEmailOtpCode("");
                }}
                className="mt-2 text-xs font-semibold text-emerald-700 hover:text-emerald-900"
              >
                Use different credentials
              </button>
            </div>
          )}

          <button
            type="submit"
            disabled={loading}
            className="mx-auto block rounded-md bg-black px-6 py-2.5 font-serif text-base font-bold text-white transition-colors hover:bg-slate-800 disabled:opacity-60"
          >
            {loading ? "Signing in..." : challengeActive ? "Verify Code" : "Login"}
          </button>

          {!challengeActive && (
            <div className="pt-1 text-center">
              <Link
                to="/forgot-password"
                className="inline-flex rounded-md bg-black px-6 py-2.5 font-serif text-base font-bold text-white transition-colors hover:bg-slate-800"
              >
                Reset Password
              </Link>
            </div>
          )}
      </form>
    </AuthFrame>
  );
}
