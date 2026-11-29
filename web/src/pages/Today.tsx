// The landing page: what needs attention right now.
import { useEffect, useReducer, useState } from "react";
import { Link } from "react-router-dom";
import { useCan, useMe, useNow, useQ, useRun } from "../store";
import { addDays, cx, fmtDate, fmtDay, fmtMinutes, fmtTime, iso, pad, parse, startOfDay } from "../lib";
import { Badge, Button, Card, Empty, Loading, PageHeader, StatusBadge, TONES } from "../ui";

export function TodayPage() {
  const me = useMe();
  const can = useCan();
  const now = useNow();
  const start = startOfDay(now);
  const feed = useQ<any[]>("calendar.feed", { start: iso(start), end: iso(addDays(start, 1)), kinds: ["job", "event", "delivery", "promised"] }, { enabled: can.view("schedule"), refetchInterval: 60_000 });
  const board = useQ<any[]>("bays.board", {}, { enabled: can.view("bays"), refetchInterval: 60_000 });
  const problems = useQ<any[]>("work_orders.list", { status: "open" }, { enabled: can.view("work_orders") });
  const low = useQ<any[]>("inventory.reorder_suggestions", {}, { enabled: can.view("inventory") });
  const team = useQ<any[]>("employees.list", {}, { enabled: can.view("team") });
  const intake = useQ<any[]>("intake.list", { status: "pending" }, { enabled: can.view("intake") });

  const jobs = (feed.data ?? []).filter((i) => i.kind === "job");
  const mine = jobs.filter((j) => j.employee_id && j.employee_id === me.user.employee_id);
  const flagged = (problems.data ?? []).filter((w) => w.needs_reassignment > 0);
  const unscheduled = (problems.data ?? []).filter((w) => w.status === "draft");
  const certs = (team.data ?? []).flatMap((e) => e.certs.filter((c: any) => c.status !== "valid" && e.active).map((c: any) => ({ ...c, employee: e.name })));
  // A bay is in use when a job currently holds it, whether or not work is actively underway.
  const inUse = (board.data ?? []).filter((b) => ["occupied", "paused", "holding", "scheduled_now"].includes(b.status)).length;

  return (
    <div>
      <PageHeader title={`${now.getHours() < 12 ? "Good morning" : now.getHours() < 18 ? "Good afternoon" : "Good evening"}, ${me.user.name.split(" ")[0]}`}
        subtitle={fmtDay(now, { weekday: "long", month: "long", day: "numeric" })} />

      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label="Jobs today" value={jobs.length} to="/calendar?view=day" />
        <Stat label="Bays in use" value={board.data ? `${inUse} of ${board.data.length}` : "—"} to="/bays" />
        <Stat label="Waiting for review" value={intake.data?.length ?? "—"} to="/intake" tone={intake.data?.length ? "teal" : undefined} />
        <Stat label="Need attention" value={flagged.length + certs.filter((c) => c.status === "expired").length} to="/work-orders" tone={flagged.length ? "red" : undefined} />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title={me.user.role === "mechanic" ? "My jobs today" : "Today's schedule"} pad={false} actions={<Link className="link text-sm" to="/calendar?view=day">Open calendar</Link>}>
          {feed.isLoading ? <Loading /> : (me.user.role === "mechanic" ? mine : feed.data ?? []).length === 0 ? <Empty title="Nothing scheduled today" /> : (
            <ul className="divide-y divide-slate-100">
              {(me.user.role === "mechanic" ? mine : feed.data ?? []).map((i) => (
                <li key={i.id} className="flex items-center gap-3 px-4 py-2 text-sm">
                  <span className="w-28 shrink-0 text-xs text-slate-500">{fmtTime(i.start)} – {fmtTime(i.end)}</span>
                  <span className="min-w-0 flex-1 truncate">
                    {i.work_order_id ? <Link className="font-medium text-slate-900 hover:underline" to={`/work-orders/${i.work_order_id}`}>{i.title}</Link> : <span className="font-medium text-slate-900">{i.title}</span>}
                    <span className="ml-2 text-slate-500">{[i.employee_name, i.bay_name].filter(Boolean).join(" · ")}</span>
                  </span>
                  {i.status && <StatusBadge status={i.status} />}
                </li>
              ))}
            </ul>
          )}
        </Card>

        <div className="space-y-4">
          {can.view("work_orders") && <CheckIn />}
          {flagged.length > 0 && (
            <Card title="Jobs that need reassigning" pad={false}>
              <ul className="divide-y divide-slate-100">
                {flagged.map((w) => (
                  <li key={w.id} className="px-4 py-2 text-sm"><Link className="link font-medium" to={`/work-orders/${w.id}`}>#{w.number} {w.vehicle_title}</Link> <span className="text-slate-500">· {w.customer_name}</span> <Badge tone="red">{w.needs_reassignment} job{w.needs_reassignment > 1 ? "s" : ""}</Badge></li>
                ))}
              </ul>
            </Card>
          )}
          {can.view("work_orders") && (
            <Card title="Not yet scheduled" pad={false}>
              {unscheduled.length === 0 ? <Empty title="Every open work order is on the schedule" /> : (
                <ul className="divide-y divide-slate-100">
                  {unscheduled.slice(0, 6).map((w) => (
                    <li key={w.id} className="flex justify-between px-4 py-2 text-sm"><Link className="link font-medium" to={`/work-orders/${w.id}`}>#{w.number} {w.vehicle_title}</Link><span className="text-slate-500">{w.customer_name}</span></li>
                  ))}
                </ul>
              )}
            </Card>
          )}
          {can.view("team") && certs.length > 0 && (
            <Card title="Certifications expiring" pad={false}>
              <ul className="divide-y divide-slate-100">
                {certs.slice(0, 6).map((c) => (
                  <li key={c.id} className="flex items-center justify-between px-4 py-2 text-sm"><span><b className="font-medium">{c.employee}</b> · {c.name}</span><span className="flex items-center gap-2 text-slate-500">{fmtDate(c.expires_on)} <StatusBadge status={c.status} /></span></li>
                ))}
              </ul>
            </Card>
          )}
          {can.view("inventory") && (low.data?.length ?? 0) > 0 && (
            <Card title="Parts to reorder" pad={false} actions={<Link className="link text-sm" to="/inventory">Inventory</Link>}>
              <ul className="divide-y divide-slate-100">
                {low.data!.slice(0, 6).map((p) => (
                  <li key={p.id} className="flex justify-between px-4 py-2 text-sm"><span><b className="font-medium">{p.name}</b> <span className="text-slate-500">{p.sku}</span></span><span className="text-slate-500">{p.available} available · order {p.suggested_qty}</span></li>
                ))}
              </ul>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}

/**
 * The front desk's list of who is due in today. "Check In" records that the
 * customer has arrived; from then on their row counts how long they have waited,
 * coloured by how that compares with the time their services should take.
 */
function CheckIn() {
  const can = useCan();
  const run = useRun();
  const arrivals = useQ<any[]>("work_orders.arrivals", {}, { refetchInterval: 60_000 });
  const [busy, setBusy] = useState<string | null>(null);
  const canCheckIn = can.edit("work_orders");

  const act = async (id: string, name: string, ok: string) => {
    setBusy(id);
    await run(name, { id }, { ok });
    // Hold the button until the list has caught up, so it can't be pressed twice.
    await arrivals.refetch({ cancelRefetch: false });
    setBusy(null);
  };

  return (
    <Card title="Customer check-in" pad={false}>
      {arrivals.isLoading ? <Loading /> : !arrivals.data?.length ? <Empty title="No customers expected today" /> : (
        <ul className="divide-y divide-slate-100">
          {arrivals.data.map((a) => (
            <li key={a.id} className="flex items-center gap-3 px-4 py-2 text-sm">
              <span className="w-14 shrink-0 text-xs text-slate-500">{fmtTime(a.expected_at)}</span>
              <span className="min-w-0 flex-1 truncate">
                <Link className="link font-medium" to={`/work-orders/${a.id}`}>{a.customer_name}</Link>
                <span className="ml-2 text-slate-500">{a.vehicle_title} · #{a.number}</span>
              </span>
              {a.waiting_seconds != null ? (
                <span className="flex shrink-0 items-center gap-1">
                  <span className="text-slate-600" title={`Checked in at ${fmtTime(a.checked_in_at)}${a.expected_service_seconds ? ` · expected service time ${fmtMinutes(Math.round(a.expected_service_seconds / 60))}` : ""}`}>Waiting <WaitTimer seconds={a.waiting_seconds} asOf={arrivals.dataUpdatedAt} expected={a.expected_service_seconds} /></span>
                  {canCheckIn && <Button size="sm" variant="ghost" busy={busy === a.id} onClick={() => act(a.id, "work_orders.undo_check_in", `${a.customer_name}'s check-in was undone.`)}>Undo</Button>}
                </span>
              ) : canCheckIn ? <Button size="sm" variant="primary" className="shrink-0" busy={busy === a.id} onClick={() => act(a.id, "work_orders.check_in", `${a.customer_name} is checked in.`)}>Check In</Button>
              : <span className="shrink-0 text-xs text-slate-400">Not checked in</span>}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

/**
 * The colour of a wait, from how much of the expected service time (all the services
 * on the work order, in seconds) has gone by: green below 80%, yellow from 80%, red
 * once it is used up. Whole seconds, so the colour turns on the second the clock
 * shows. With no expected time there is nothing to judge the wait by.
 */
function waitTone(waited: number, expected?: number | null) {
  if (!expected || expected <= 0) return "slate";
  if (waited >= expected) return "red";
  return waited * 5 >= expected * 4 ? "amber" : "green";
}

/**
 * A running clock. The server said the wait was `seconds` long at the moment the
 * list was loaded (`asOf`, on this browser's clock), so all that is counted here is
 * the time since then: a device whose clock is wrong still shows the right wait.
 * `expected` is what colours it: see waitTone.
 */
function WaitTimer({ seconds, asOf, expected }: { seconds: number; asOf: number; expected?: number | null }) {
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  const waitedMs = () => Math.max(0, seconds * 1000 + (Date.now() - asOf));
  useEffect(() => {
    // Redraw just after each whole second of the wait, so the clock never skips or repeats one.
    let timer: number;
    const next = () => { timer = window.setTimeout(() => { redraw(); next(); }, 1010 - (waitedMs() % 1000)); };
    next();
    return () => clearTimeout(timer);
  }, [seconds, asOf]);
  const total = Math.floor(waitedMs() / 1000);
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  return <span role="timer" className={cx("rounded px-1.5 py-0.5 font-medium tabular-nums", TONES[waitTone(total, expected)])}>{h ? `${h}:${pad(m)}` : m}:{pad(s)}</span>;
}

function Stat({ label, value, to, tone }: { label: string; value: any; to: string; tone?: "red" | "teal" }) {
  return (
    <Link to={to} className="card block p-4 hover:border-brand-500">
      <div className="text-xs font-medium text-slate-500">{label}</div>
      <div className={`mt-1 text-2xl font-semibold ${tone === "red" ? "text-red-700" : tone === "teal" ? "text-brand-700" : "text-slate-900"}`}>{value}</div>
    </Link>
  );
}

export const _unused = parse;
