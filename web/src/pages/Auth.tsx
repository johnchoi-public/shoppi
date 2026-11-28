import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { endSession, get, post, startSession } from "../api";
import { Button, Checkbox, Field, Input, Loading, Notice, useForm } from "../ui";

function AuthLayout({ title, subtitle, children }: { title: string; subtitle?: ReactNode; children: ReactNode }) {
  return (
    <div className="flex min-h-full items-center justify-center bg-slate-100 p-4">
      <div className="w-full max-w-sm">
        <div className="mb-5 flex items-center justify-center gap-2">
          <span className="flex h-9 w-9 items-center justify-center rounded-lg bg-brand-700 text-lg font-bold text-white">S</span>
          <span className="text-xl font-semibold text-slate-900">Shoppi</span>
        </div>
        <div className="card p-6">
          <h1 className="text-lg font-semibold text-slate-900">{title}</h1>
          {subtitle && <p className="mt-1 text-sm text-slate-500">{subtitle}</p>}
          <div className="mt-4">{children}</div>
        </div>
      </div>
    </div>
  );
}

/** `onPending`: the server took the form but is waiting for an emailed link to be opened, so there is no session yet. */
function useSubmit(action: () => Promise<any>, after: string = "/", onPending?: () => void) {
  const qc = useQueryClient();
  const nav = useNavigate();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const res = await action();
      if (res?.pending) {
        onPending?.();
        return;
      }
      // Confirms the browser is really signed in (and falls back if it dropped the cookie),
      // so a sign-in can never "succeed" and leave the form sitting there.
      await startSession(res?.token);
      await qc.invalidateQueries({ queryKey: ["me"] });
      nav(after);
    } catch (err: any) {
      setError(err?.message ?? "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }
  return { submit, error, busy };
}

/** What this server offers on its sign-in pages: Google, open sign-up, emailed links. */
function useAuthConfig() {
  return useQuery<{ google: boolean; signup: boolean; email: boolean }>({ queryKey: ["auth-config"], queryFn: () => get("/api/auth/config"), staleTime: 60_000 });
}

/** One-time links carry their token after the #, which browsers never send to a server. Read it once and take it out of the address bar. */
function useLinkToken(): string {
  const [token] = useState(() => location.hash.slice(1));
  useEffect(() => {
    if (location.hash) history.replaceState(null, "", location.pathname);
  }, []);
  return token;
}

function GoogleButton() {
  const config = useAuthConfig();
  if (!config.data?.google) return null;
  return (
    <>
      <div className="my-4 flex items-center gap-3 text-xs text-slate-400"><span className="h-px flex-1 bg-slate-200" />or<span className="h-px flex-1 bg-slate-200" /></div>
      <a href="/api/auth/google/start" className="flex w-full items-center justify-center gap-2 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50">
        Sign in with Google
      </a>
    </>
  );
}

export function Login() {
  const [f, set] = useForm({ email: "", password: "" });
  const [params] = useSearchParams();
  const config = useAuthConfig();
  const { submit, error, busy } = useSubmit(() => post("/api/auth/login", f));
  return (
    <AuthLayout title="Sign in" subtitle="Manage your shop's schedule, customers and parts.">
      <form onSubmit={submit} className="space-y-3">
        {(error || params.get("error")) && <Notice tone="red">{error || params.get("error")}</Notice>}
        {!error && params.get("reset") && <Notice tone="green">Your password has been changed. Sign in with the new one.</Notice>}
        <Field label="Email"><Input type="email" autoComplete="email" required autoFocus value={f.email} onChange={set("email")} /></Field>
        <Field label="Password"><Input type="password" autoComplete="current-password" required value={f.password} onChange={set("password")} /></Field>
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Sign in</Button>
      </form>
      <p className="mt-2 text-right text-xs"><Link className="link" to="/forgot">Forgot password?</Link></p>
      <GoogleButton />
      {config.data?.signup && <p className="mt-4 text-center text-sm text-slate-500">New shop? <Link className="link" to="/signup">Create an account</Link></p>}
    </AuthLayout>
  );
}

const TIMEZONES = ["America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu", "America/Toronto", "America/Vancouver", "Europe/London"];

export function Signup() {
  const guess = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const [f, set] = useForm({ shop_name: "", name: "", email: "", password: "", timezone: guess || "America/New_York", starter: true });
  const [sent, setSent] = useState(false);
  const config = useAuthConfig();
  const { submit, error, busy } = useSubmit(() => post("/api/auth/signup", f), "/", () => setSent(true));
  const zones = TIMEZONES.includes(f.timezone) ? TIMEZONES : [f.timezone, ...TIMEZONES];
  if (config.data && !config.data.signup) {
    return (
      <AuthLayout title="Sign-up is closed">
        <p className="text-sm text-slate-600">New shops can't be created here. If your shop already uses Shoppi, ask its owner for an invite link.</p>
        <p className="mt-4 text-sm"><Link className="link" to="/login">Go to sign in</Link></p>
      </AuthLayout>
    );
  }
  if (sent) {
    // The same message whether or not that address already has an account: the email says which.
    return (
      <AuthLayout title="Check your email">
        <p className="text-sm text-slate-600">We've sent a message to <b>{f.email}</b>. Open the link in it and enter your password again to finish setting up your shop. It works once and expires in 24 hours.</p>
        <p className="mt-2 text-sm text-slate-500">Nothing has been created yet. No message? Check the address and your spam folder, then try again.</p>
        <p className="mt-4 text-sm"><button className="link" onClick={() => setSent(false)}>Back to the form</button></p>
      </AuthLayout>
    );
  }
  return (
    <AuthLayout title="Set up your shop" subtitle="You'll be the owner. You can invite your team afterwards.">
      <form onSubmit={submit} className="space-y-3">
        {error && <Notice tone="red">{error}</Notice>}
        <Field label="Shop name"><Input required autoFocus value={f.shop_name} onChange={set("shop_name")} placeholder="e.g. Northside Auto & Truck" /></Field>
        <Field label="Your name"><Input required autoComplete="name" value={f.name} onChange={set("name")} /></Field>
        <Field label="Email"><Input type="email" required autoComplete="email" value={f.email} onChange={set("email")} /></Field>
        <Field label="Password" hint="At least 8 characters."><Input type="password" required minLength={8} autoComplete="new-password" value={f.password} onChange={set("password")} /></Field>
        <Field label="Shop timezone" hint="All times in the app are shown in this timezone.">
          <select className="input" value={f.timezone} onChange={set("timezone")}>{zones.map((z) => <option key={z}>{z}</option>)}</select>
        </Field>
        <Checkbox label="Start with typical bays and a service catalog (you can edit them)" checked={f.starter} onChange={set("starter")} />
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Create shop</Button>
      </form>
      <p className="mt-4 text-center text-sm text-slate-500">Already have an account? <Link className="link" to="/login">Sign in</Link></p>
    </AuthLayout>
  );
}

export function Invite() {
  const { token = "" } = useParams();
  const info = useQuery({ queryKey: ["invite", token], queryFn: () => get(`/api/auth/invite/${token}`), retry: false });
  const [f, set] = useForm({ name: "", password: "" });
  const { submit, error, busy } = useSubmit(() => post(`/api/auth/invite/${token}`, f));
  if (info.isLoading) return <Loading />;
  if (info.isError) {
    return <AuthLayout title="Invite not found"><Notice tone="red">{(info.error as any)?.message}</Notice><p className="mt-4 text-sm"><Link className="link" to="/login">Go to sign in</Link></p></AuthLayout>;
  }
  const d = info.data;
  return (
    <AuthLayout title={`Join ${d.shop_name}`} subtitle={<>You've been invited as <b className="capitalize">{d.role}</b> ({d.email}).</>}>
      <form onSubmit={submit} className="space-y-3">
        {error && <Notice tone="red">{error}</Notice>}
        {!d.has_account && <Field label="Your name"><Input required autoFocus value={f.name} onChange={set("name")} /></Field>}
        <Field label={d.has_account ? "Your Shoppi password" : "Choose a password"} hint={d.has_account ? "You already have an account with this email." : "At least 8 characters."}>
          <Input type="password" required minLength={8} value={f.password} onChange={set("password")} />
        </Field>
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Join shop</Button>
      </form>
    </AuthLayout>
  );
}

/**
 * Where the link in the sign-up email lands. Opening it is not enough: the person
 * enters the password they chose, which shows they are the one who signed up and
 * not just someone (or some mail scanner) who opened a message sent to them.
 */
export function Verify() {
  const token = useLinkToken();
  const [password, setPassword] = useState("");
  const { submit, error, busy } = useSubmit(() => post("/api/auth/verify", { token, password }));
  if (!token) {
    return (
      <AuthLayout title="This link didn't work">
        <Notice tone="red">This link is incomplete. Open the link from the email again.</Notice>
        <p className="mt-4 text-sm"><Link className="link" to="/signup">Sign up again</Link> · <Link className="link" to="/login">Sign in</Link></p>
      </AuthLayout>
    );
  }
  return (
    <AuthLayout title="Finish setting up your shop" subtitle="Your email address is confirmed. Enter the password you chose when you signed up.">
      <form onSubmit={submit} className="space-y-3">
        {error && <Notice tone="red">{error}</Notice>}
        <Field label="Password"><Input type="password" required autoFocus autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} /></Field>
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Create my shop</Button>
      </form>
      <p className="mt-4 text-center text-sm text-slate-500">Didn't sign up, or forgot what you chose? <Link className="link" to="/signup">Start again</Link></p>
    </AuthLayout>
  );
}

export function Forgot() {
  const config = useAuthConfig();
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await post("/api/auth/password/forgot", { email });
      setSent(true);
    } catch (err: any) {
      setError(err?.message ?? "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }
  const back = <p className="mt-4 text-sm"><Link className="link" to="/login">Back to sign in</Link></p>;
  if (config.data && !config.data.email) {
    return (
      <AuthLayout title="Reset your password">
        <p className="text-sm text-slate-600">This server doesn't send email, so it can't send you a reset link. Ask the person who runs it (or your shop's owner) for a password reset link.</p>
        {back}
      </AuthLayout>
    );
  }
  if (sent) {
    return (
      <AuthLayout title="Check your email">
        <p className="text-sm text-slate-600">If <b>{email}</b> has an account, we've sent it a link to choose a new password. It works once and expires in an hour.</p>
        {back}
      </AuthLayout>
    );
  }
  return (
    <AuthLayout title="Reset your password" subtitle="We'll email you a link to choose a new one.">
      <form onSubmit={submit} className="space-y-3">
        {error && <Notice tone="red">{error}</Notice>}
        <Field label="Email"><Input type="email" autoComplete="email" required autoFocus value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Send the link</Button>
      </form>
      {back}
    </AuthLayout>
  );
}

/** Where a password-reset link lands (emailed, or handed over by whoever runs the server). */
export function Reset() {
  const qc = useQueryClient();
  const nav = useNavigate();
  const token = useLinkToken();
  const [f, set] = useForm({ password: "", again: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (f.password !== f.again) {
      setError("The two passwords don't match.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await post("/api/auth/password/reset", { token, password: f.password });
      // Every session of the account has just been ended, including one in this browser.
      endSession();
      qc.clear();
      qc.setQueryData(["me"], null);
      nav("/login?reset=1");
    } catch (err: any) {
      setError(err?.message ?? "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }
  if (!token) {
    return (
      <AuthLayout title="This link didn't work">
        <Notice tone="red">This link is incomplete. Open the link you were sent again, or ask for a new one.</Notice>
        <p className="mt-4 text-sm"><Link className="link" to="/forgot">Ask for a new link</Link></p>
      </AuthLayout>
    );
  }
  return (
    <AuthLayout title="Choose a new password" subtitle="You'll be signed out everywhere, then sign in with the new one.">
      <form onSubmit={submit} className="space-y-3">
        {error && <Notice tone="red">{error}</Notice>}
        <Field label="New password" hint="At least 8 characters."><Input type="password" required minLength={8} autoFocus autoComplete="new-password" value={f.password} onChange={set("password")} /></Field>
        <Field label="New password again"><Input type="password" required minLength={8} autoComplete="new-password" value={f.again} onChange={set("again")} /></Field>
        <Button type="submit" variant="primary" className="w-full" busy={busy}>Change password</Button>
      </form>
    </AuthLayout>
  );
}
