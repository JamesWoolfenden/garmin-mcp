import React, { useState, useEffect, useRef, useCallback } from "react";
import { shortDate } from "./lib/chart";
import { getEvents, createEvent, deleteEvent, getTrainingPlan } from "./lib/api";
import {
  PLAN_DEFAULT_WEEKS, groupByPhase, currentWeekIndex, isPastWeek, barPercent, maxHours,
  visibleWeeks, statusInfo, phaseLabel, defaultPriority, eventErrorMessage,
  formatWeekStart, todayIso, maxEventDate, tourLine, daysBadge, eventExtras,
} from "./lib/plan";

const muted = { fontSize: "12px", color: "var(--muted)" };

function StatusChip({ status }) {
  const s = statusInfo(status);
  return <span className={`plan-chip plan-chip-${status || "none"}`}><span aria-hidden="true">{s.icon}</span> {s.label}</span>;
}

function PhaseBadge({ phase }) {
  return <span className={`plan-phase-badge plan-phase-${phase}`}>{phaseLabel(phase)}</span>;
}

function PlanSummary({ plan, weeks, curIdx }) {
  const ref = weeks[curIdx >= 0 ? curIdx : 0];
  const ev = plan.event;
  return (
    <div>
      {plan.message && <p style={{ fontSize: "13px", marginBottom: "6px" }}>{plan.message}</p>}
      {ev && (
        <p data-testid="plan-event" style={{ fontSize: "13px", marginBottom: "6px" }}>
          <strong>{ev.name}</strong>, {shortDate(ev.date)} {String(ev.date).slice(0, 4)}
          {ref?.weeks_to_event != null && <> · {ref.weeks_to_event} {ref.weeks_to_event === 1 ? "week" : "weeks"} to go</>}
        </p>
      )}
      {plan.tour && (
        <p data-testid="plan-tour" style={{ fontSize: "13px", marginBottom: "6px" }}>{tourLine(plan.tour)}</p>
      )}
      {plan.readiness?.note && (
        <p data-testid="plan-readiness" role="status" className="plan-adjust">
          <strong>{plan.readiness.reaches_target ? "Tour readiness: on target." : "Tour readiness: short of target."}</strong>{" "}
          {plan.readiness.note}
        </p>
      )}
      {plan.event_source === "profile_goal" && (
        <p style={{ ...muted, marginBottom: "6px" }}>Using the goal from your settings; add an A event below to replace it</p>
      )}
    </div>
  );
}

function AdjustBanner({ progress }) {
  if (!progress?.adjust) return null;
  return (
    <div data-testid="plan-adjust" role="status" className="plan-adjust">
      <div style={{ fontWeight: 600 }}><span aria-hidden="true">⚠</span> Suggested adjustment</div>
      {progress.adjust_reasons?.length > 0 && (
        <ul style={{ margin: "4px 0 0 18px" }}>
          {progress.adjust_reasons.map((r, i) => <li key={i}>{r}</li>)}
        </ul>
      )}
      {progress.adjust_actions?.length > 0 && (
        <>
          <div style={{ marginTop: "6px", fontWeight: 600 }}>What to do</div>
          <ul style={{ margin: "4px 0 0 18px" }}>
            {progress.adjust_actions.map((a, i) => <li key={i}>{a}</li>)}
          </ul>
        </>
      )}
    </div>
  );
}

function ThisWeek({ week, progress }) {
  const cw = progress?.current_week;
  if (!cw && !week) return null;
  const phase = week?.phase;
  return (
    <div data-testid="plan-this-week" className="plan-card">
      <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap", marginBottom: "6px" }}>
        <span style={{ fontWeight: 600, fontSize: "13px" }}>This week</span>
        {phase && <PhaseBadge phase={phase} />}
        {cw && <StatusChip status={cw.status} />}
      </div>
      <div style={{ display: "flex", gap: "16px", flexWrap: "wrap", fontSize: "13px" }}>
        {week && <span>Target {week.target_hours.toFixed(1)} h</span>}
        {(week?.target_load ?? cw?.target_load) != null && <span>Target load {Math.round(week?.target_load ?? cw.target_load)}</span>}
        {cw && <span>{Math.round(cw.actual_load_so_far)} so far</span>}
        {cw && <span>{Math.round(cw.load_remaining)} remaining</span>}
        {cw && <span>{cw.days_left} {cw.days_left === 1 ? "day" : "days"} left</span>}
      </div>
    </div>
  );
}

function WeeksTable({ weeks, curIdx, eventBlock }) {
  const [showAll, setShowAll] = useState(false);
  const today = todayIso();
  const shown = visibleWeeks(weeks, showAll);
  const max = maxHours(weeks);
  const groups = groupByPhase(shown);
  const full = groupByPhase(weeks);
  const total = (phase, start) => {
    // count the full group a displayed group belongs to (shown may be a prefix)
    const g = full.find((x) => x.weeks[0].week_start === start) || full.find((x) => x.phase === phase);
    return g ? g.weeks.length : 0;
  };
  return (
    <div>
      <div style={{ overflowX: "auto" }}>
        <table className="power-table plan-table" aria-label="Planned weeks">
          <thead>
            <tr>
              <th scope="col">Week</th>
              <th scope="col">Phase</th>
              <th scope="col">Hours</th>
              <th scope="col">Load</th>
              <th scope="col">Long ride</th>
              <th scope="col">Notes</th>
            </tr>
          </thead>
          <tbody>
            {groups.map((g) => (
              <React.Fragment key={g.weeks[0].week_start}>
                <tr data-testid="plan-phase-row" className={`plan-group plan-phase-${g.phase}`}>
                  <th colSpan={6} scope="colgroup">{phaseLabel(g.phase)} · {total(g.phase, g.weeks[0].week_start)} {total(g.phase, g.weeks[0].week_start) === 1 ? "week" : "weeks"}</th>
                </tr>
                {g.weeks.map((w) => {
                  const idx = weeks.indexOf(w);
                  const current = idx === curIdx;
                  const past = !current && isPastWeek(w, today);
                  return (
                    <tr key={w.week_start} data-testid="plan-week-row"
                      className={`plan-row plan-phase-${w.phase}${current ? " plan-current" : ""}${past ? " plan-past" : ""}`}
                      aria-current={current ? "date" : undefined}>
                      <th scope="row">{formatWeekStart(w.week_start)}</th>
                      <td>{phaseLabel(w.phase)}</td>
                      <td className="plan-hours">
                        <span className="power-num">{w.target_hours.toFixed(1)}</span>{" "}
                        <span className="power-bar" aria-hidden="true" style={{ display: "inline-block", verticalAlign: "middle", width: "50px" }}>
                          <div style={{ width: `${barPercent(w.target_hours, max)}%` }} />
                        </span>
                      </td>
                      <td className="power-num">{Math.round(w.target_load)}</td>
                      <td className="power-num">{w.long_ride_hours != null ? w.long_ride_hours.toFixed(1) : "—"}</td>
                      <td style={{ fontSize: "12px" }}>
                        {w.recovery && <span className="dup-badge">recovery</span>}
                        {w.back_to_back && <span> back-to-back {w.back_to_back.days}×{w.back_to_back.hours_per_day} h</span>}
                        {(w.events || []).map((n) => <span key={n}> {n}</span>)}
                      </td>
                    </tr>
                  );
                })}
              </React.Fragment>
            ))}
            {eventBlock && shown.length === weeks.length && (
              <tr data-testid="plan-tour-row" className="plan-row plan-phase-event">
                <th scope="row" colSpan={6}>
                  Tour: {shortDate(eventBlock.start)} to {shortDate(eventBlock.end)} ({eventBlock.days} days)
                </th>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {weeks.length > PLAN_DEFAULT_WEEKS && (
        <button type="button" className="link-btn" style={{ marginTop: "6px" }} onClick={() => setShowAll((v) => !v)}>
          {showAll ? `Show first ${PLAN_DEFAULT_WEEKS} weeks` : `Show all ${weeks.length} weeks`}
        </button>
      )}
    </div>
  );
}

function RecentWeeks({ progress }) {
  const recent = progress?.recent_weeks || [];
  return (
    <div style={{ marginTop: "12px" }}>
      {recent.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <table className="power-table" aria-label="Recent weeks, planned vs actual">
            <thead>
              <tr>
                <th scope="col">Week</th>
                <th scope="col">Planned load</th>
                <th scope="col">Actual load</th>
                <th scope="col">Status</th>
              </tr>
            </thead>
            <tbody>
              {recent.map((r) => (
                <tr key={r.week_start} data-testid="plan-recent-row">
                  <th scope="row">{formatWeekStart(r.week_start)}</th>
                  <td className="power-num">{Math.round(r.target_load)}</td>
                  <td className="power-num">{Math.round(r.actual_load)}</td>
                  <td><StatusChip status={r.status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {progress?.outdoor_climbing_m_last_weeks != null && (
        <p style={{ ...muted, marginTop: "6px" }}>
          Outdoor climbing, last weeks: {progress.outdoor_climbing_m_last_weeks} m. Zwift climbing is not counted.
        </p>
      )}
    </div>
  );
}

function About({ plan }) {
  const items = [...(plan.assumptions || []), ...(plan.baseline?.notes || []), ...(plan.notes || [])];
  return (
    <details style={{ ...muted, marginTop: "10px" }}>
      <summary style={{ cursor: "pointer" }}>About this plan</summary>
      <p style={{ margin: "6px 0 0" }}>This is generic advice, not coaching. It does not know about illness, injury, work or life, so adjust it to how you feel.</p>
      {items.length > 0 && (
        <ul style={{ margin: "6px 0 0 18px" }}>
          {items.map((n, i) => <li key={i}>{n}</li>)}
        </ul>
      )}
    </details>
  );
}

function EventsEditor({ eventsData, eventsError, onChanged }) {
  const events = eventsData?.events || [];
  const fallback = eventsData?.profile_goal_fallback;
  const [name, setName] = useState("");
  const [date, setDate] = useState("");
  const [priorityPick, setPriorityPick] = useState(null);
  const [days, setDays] = useState("1");
  const [distance, setDistance] = useState("");
  const [climbing, setClimbing] = useState("");
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const [confirmId, setConfirmId] = useState(null);
  const mounted = useRef(true);
  useEffect(() => () => { mounted.current = false; }, []);
  const priority = priorityPick || defaultPriority(events);

  const add = async (e) => {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const extras = eventExtras({ days, distance, climbing });
      if (Object.keys(extras).length) await createEvent(name.trim(), date, priority, extras);
      else await createEvent(name.trim(), date, priority);
      if (!mounted.current) return;
      setName(""); setDate(""); setPriorityPick(null); setDays("1"); setDistance(""); setClimbing("");
      onChanged();
    } catch (err) {
      if (mounted.current) setError(eventErrorMessage(err));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const remove = async (id) => {
    setError(null);
    setBusy(true);
    try {
      await deleteEvent(id);
      if (!mounted.current) return;
      setConfirmId(null);
      onChanged();
    } catch (err) {
      if (mounted.current) { setError(eventErrorMessage(err)); setConfirmId(null); }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const now = new Date();
  const field = { fontSize: "13px", padding: "6px 8px", borderRadius: "var(--radius)", border: "1px solid var(--border)", background: "transparent", color: "var(--text)" };

  return (
    <details open style={{ marginTop: "12px" }}>
      <summary style={{ cursor: "pointer", fontSize: "13px", fontWeight: 600, color: "var(--muted)" }}>Target events</summary>
      {eventsError && <p role="alert" style={{ fontSize: "13px", color: "var(--over)", margin: "6px 0" }}>Couldn't load your events. {eventsError}</p>}
      {(events.length > 0 || fallback) && (
        <ul aria-label="Target events" className="plan-events">
          {events.map((ev) => (
            <li key={ev.id}>
              <span className={`plan-prio plan-prio-${ev.priority}`}>{ev.priority}</span>
              <span style={{ flex: 1 }}>{ev.name} <span style={muted}>{shortDate(ev.date)} {String(ev.date).slice(0, 4)}</span>
                {daysBadge(ev) && <> <span className="dup-badge">{daysBadge(ev)}</span></>}</span>
              {confirmId === ev.id ? (
                <span style={{ fontSize: "13px" }}>
                  Delete?{" "}
                  <button type="button" className="link-btn" disabled={busy} onClick={() => remove(ev.id)}>Yes</button>{" "}
                  <button type="button" className="link-btn" disabled={busy} onClick={() => setConfirmId(null)}>No</button>
                </span>
              ) : (
                <button type="button" className="delete-btn" aria-label={`Delete ${ev.name}`} onClick={() => setConfirmId(ev.id)}>✕</button>
              )}
            </li>
          ))}
        </ul>
      )}
      {fallback && (
        <p data-testid="fallback-goal" style={{ ...muted, margin: "6px 0" }}>
          <span className="plan-prio plan-prio-A">A</span> {fallback.name}, {shortDate(fallback.date)} {String(fallback.date).slice(0, 4)}
          <span> (from your settings; it has no length, distance or climbing, so it can't be edited here). </span>
          <button
            type="button"
            className="link-btn"
            onClick={() => {
              setName(fallback.name || "");
              setDate(String(fallback.date || "").slice(0, 10));
              setPriorityPick("A");
              setError(null);
            }}
          >
            Use as an A event
          </button>
          <span> to add days, distance and climbing.</span>
        </p>
      )}
      <form onSubmit={add} style={{ display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "flex-end", marginTop: "8px" }}>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px", flex: "1 1 160px" }}>
          Event name
          <input type="text" value={name} maxLength={120} required onChange={(e) => setName(e.target.value)} style={field} />
        </label>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px" }}>
          Event date
          <input type="date" value={date} required min={todayIso(now)} max={maxEventDate(now)} onChange={(e) => setDate(e.target.value)} style={field} />
        </label>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px" }}>
          Priority
          <select value={priority} onChange={(e) => setPriorityPick(e.target.value)} style={field}>
            <option value="A">A</option>
            <option value="B">B</option>
            <option value="C">C</option>
          </select>
        </label>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px", width: "70px" }}>
          Days
          <input type="number" value={days} min={1} max={60} step={1} onChange={(e) => setDays(e.target.value)} style={field} />
        </label>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px", width: "100px" }}>
          Distance km
          <input type="number" value={distance} min={1} max={20000} placeholder="optional" onChange={(e) => setDistance(e.target.value)} style={field} />
        </label>
        <label style={{ ...muted, display: "flex", flexDirection: "column", gap: "2px", width: "100px" }}>
          Climbing m
          <input type="number" value={climbing} min={0} max={200000} placeholder="optional" onChange={(e) => setClimbing(e.target.value)} style={field} />
        </label>
        <button type="submit" className="push-btn active" disabled={busy || !name.trim() || !date}>Add event</button>
      </form>
      {error && <p role="alert" style={{ fontSize: "13px", color: "var(--over)", marginTop: "6px" }}>{error}</p>}
    </details>
  );
}

export function TrainingPlan() {
  const [plan, setPlan] = useState(null);
  const [eventsData, setEventsData] = useState(null);
  const [planError, setPlanError] = useState(null);
  const [eventsError, setEventsError] = useState(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    (async () => {
      const [p, ev] = await Promise.allSettled([getTrainingPlan(), getEvents()]);
      if (cancelled) return;
      if (p.status === "fulfilled") { setPlan(p.value); setPlanError(null); }
      else {
        const msg = p.reason?.message || "";
        setPlanError(msg.startsWith("502") ? "Garmin is unavailable right now." : msg || "Request failed.");
      }
      if (ev.status === "fulfilled") { setEventsData(ev.value); setEventsError(null); }
      else setEventsError(ev.reason?.message || "Request failed.");
      setLoading(false);
    })();
    return () => { cancelled = true; };
  }, [attempt]);

  const refetch = useCallback(() => setAttempt((n) => n + 1), []);
  const weeks = plan?.weeks || [];
  const curIdx = currentWeekIndex(weeks);

  return (
    <div>
      {loading && !plan && !planError && <p style={{ fontSize: "13px", color: "var(--muted)" }}>Loading your plan…</p>}
      {planError && (
        <p role="alert" style={{ fontSize: "13px", color: "var(--over)", marginBottom: "8px" }}>
          Couldn't load the training plan. {planError}{" "}
          <button type="button" className="link-btn" onClick={refetch}>Retry</button>
        </p>
      )}
      {plan && (
        <>
          <PlanSummary plan={plan} weeks={weeks} curIdx={curIdx} />
          {plan.status === "ok" && (
            <>
              <AdjustBanner progress={plan.progress} />
              <ThisWeek week={curIdx >= 0 ? weeks[curIdx] : null} progress={plan.progress} />
              {weeks.length > 0 && <WeeksTable weeks={weeks} curIdx={curIdx} eventBlock={plan.event_block} />}
              <RecentWeeks progress={plan.progress} />
            </>
          )}
          <About plan={plan} />
        </>
      )}
      <EventsEditor eventsData={eventsData} eventsError={eventsError} onChanged={refetch} />
    </div>
  );
}
