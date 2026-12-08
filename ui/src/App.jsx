import React, { useState, useEffect, useRef, useCallback } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { niceTicks, shortDate } from "./lib/chart";
import { logEntry, deleteFood, deleteActivity, getBalance, sendChat, getChatHistory, createGarminUploadToken, createMcpKey, getProfile, updateProfile, requestAccess, getCyclingForecast, getProgression, getPowerCurve } from "./lib/api";
import { usePush } from "./hooks/usePush";
import { RIDE_TYPES, RIDE_LENGTHS, RATING_COLOR, formatWindow, inWindow, loadRidePrefs, saveRidePrefs } from "./lib/ride";
import { POWER_DURATIONS, POWER_INDOOR, POWER_PERIODS, MAX_POWER_CALLS, POWER_RETRY_MS, MAX_POWER_429_RETRIES, loadPowerPrefs, savePowerPrefs, barPercent, formatChange, limitNote } from "./lib/power";
import { TrainingPlan } from "./TrainingPlan";
import { useAuth } from "./hooks/useAuth";
import { signInWithGoogle, signInWithEmail, registerWithEmail, signOutUser, sendVerificationEmail, refreshEmailVerified } from "./firebase";
import "./App.css";

function BalanceBar({ kcalIn, kcalBurned, kcalTarget }) {
  const net = kcalIn - kcalBurned;
  const pct = Math.min(100, Math.round((net / kcalTarget) * 100));
  const over = net > kcalTarget;
  return (
    <div className="balance-bar-wrap">
      <div className="balance-numbers">
        <span className="balance-num">
          <span className="num">{Math.round(kcalIn)}</span>
          <span className="lbl">in</span>
        </span>
        <span className="balance-minus">−</span>
        <span className="balance-num">
          <span className="num">{Math.round(kcalBurned)}</span>
          <span className="lbl">burned</span>
        </span>
        <span className="balance-minus">=</span>
        <span className={`balance-num ${over ? "over" : "ok"}`}>
          <span className="num">{Math.round(net)}</span>
          <span className="lbl">net / {Math.round(kcalTarget)} target</span>
        </span>
      </div>
      <div className="track">
        <div className={`fill ${over ? "over" : ""}`} style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}

function FoodEntry({ entry, onDelete }) {
  const hasMacros = entry.carbs_g || entry.protein_g || entry.fat_g;
  return (
    <div className="food-entry">
      <div className="food-entry-left">
        <span className="food-parsed">{entry.parsed}</span>
        <span className="food-time">
          {new Date(entry.logged_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}
          {hasMacros && ` · ${entry.carbs_g}g C · ${entry.protein_g}g P · ${entry.fat_g}g F`}
        </span>
      </div>
      <div className="food-entry-right">
        <span className="food-kcal">{Math.round(entry.kcal)} kcal</span>
        <button className="delete-btn" onClick={() => onDelete(entry.id)} aria-label="Remove">×</button>
      </div>
    </div>
  );
}

function ActivityEntry({ activity, onDelete }) {
  return (
    <div className="food-entry">
      <div className="food-entry-left">
        <span className="food-parsed">{activity.name}</span>
        <span className="food-time">
          {new Date(activity.logged_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })} · manual
          {activity.possible_duplicate && (
            <>
              {" "}
              <span className="dup-badge" title="Garmin already synced an activity for this day, so this may be double-counted">possible duplicate</span>
            </>
          )}
        </span>
      </div>
      <div className="food-entry-right">
        <span className="food-kcal">{activity.kcal} kcal</span>
        <button className="delete-btn" onClick={() => onDelete(activity.id)} aria-label="Remove">×</button>
      </div>
    </div>
  );
}

function ActivityForm({ onAdd }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [loading, setLoading] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    if (!text.trim()) return;
    setLoading(true);
    try {
      await onAdd(text.trim());
      setText(""); setOpen(false);
    } finally {
      setLoading(false);
    }
  };

  if (!open) return (
    <button className="activity-add-btn" onClick={() => setOpen(true)}>+ Add activity</button>
  );

  return (
    <form className="activity-form" onSubmit={submit}>
      <input className="log-input activity-name-input" value={text} onChange={e => setText(e.target.value)}
        placeholder="e.g. 10min indoor skydive" autoFocus autoComplete="off" maxLength={4000} />
      <button className="log-btn" type="submit" disabled={loading || !text.trim()}>
        {loading ? "…" : "Add"}
      </button>
      <button type="button" className="delete-btn" style={{fontSize:"14px"}} onClick={() => setOpen(false)}>×</button>
    </form>
  );
}

function Recommendation({ text, status }) {
  if (!text) return null;
  const icon = status === "on_track" ? "✓" : status === "over" ? "↑" : "↓";
  return (
    <div className={`rec rec-${status}`}>
      <span className="rec-icon">{icon}</span>
      <span className="rec-text">{text}</span>
    </div>
  );
}

function ReadinessBadge({ readiness }) {
  if (!readiness) return null;
  const dotClass = readiness.label.toLowerCase();
  return (
    <div className="readiness" title={readiness.driver}>
      <span className={`readiness-dot ${dotClass}`} />
      <span className="readiness-label">{readiness.label}</span>
      <span className="readiness-score">readiness · {readiness.score}/100</span>
    </div>
  );
}

function CalibrationNote({ calibration }) {
  if (!calibration || calibration.bias_kcal_per_day === 0) return null;
  const { bias_kcal_per_day, window_days } = calibration;
  const magnitude = Math.abs(bias_kcal_per_day);
  const direction = bias_kcal_per_day > 0 ? "light" : "heavy";
  return (
    <p
      className="calibration-note"
      title={`Rough estimate from ${window_days} days of logs vs. your weigh-ins — not exact.`}
    >
      Your logs run ~{magnitude} kcal/day {direction} vs. your actual weight trend.
    </p>
  );
}

function PushToggle({ pushState, onSubscribe, onUnsubscribe }) {
  if (pushState === "unsupported") return null;
  if (pushState === "subscribed")
    return <button className="push-btn active" onClick={onUnsubscribe}>Nudges on</button>;
  if (pushState === "denied")
    return <span className="push-err">Notifications blocked — check browser settings</span>;
  if (pushState.startsWith("error:"))
    return <span className="push-err" title={pushState.slice(6)}>Nudge setup failed</span>;
  return (
    <button className="push-btn" onClick={onSubscribe} disabled={pushState === "loading"}>
      {pushState === "loading" ? "Enabling…" : "Enable nudges"}
    </button>
  );
}

const CHAT_RECENT = 6;

function Chat() {
  const [messages, setMessages] = useState([]);
  const [showAll, setShowAll] = useState(false);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const bottomRef = useRef(null);

  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages]);

  useEffect(() => {
    let cancelled = false;
    getChatHistory().then(history => {
      if (!cancelled && history.length > 0) setMessages(history);
    }).catch(() => {});
    return () => { cancelled = true; };
  }, []);

  const send = async (e) => {
    e.preventDefault();
    if (!input.trim() || loading) return;
    const text = input.trim();
    setInput("");
    setMessages(prev => [...prev, { role: "user", text }]);
    setLoading(true);
    try {
      const history = messages.slice(-10).map(m => ({ role: m.role, text: m.text }));
      const { response } = await sendChat(text, history);
      setMessages(prev => [...prev, { role: "assistant", text: response }]);
    } catch {
      setMessages(prev => [...prev, { role: "assistant", text: "Sorry, something went wrong." }]);
    } finally {
      setLoading(false);
    }
  };

  // Open on the latest exchange, not the whole stored history.
  const hidden = showAll ? 0 : Math.max(0, messages.length - CHAT_RECENT);

  return (
    <div className="chat">
      <div className="chat-messages">
        {messages.length === 0 && (
          <p className="empty">Ask about your activity, sleep, heart rate…</p>
        )}
        {hidden > 0 && (
          <button type="button" className="chat-earlier" onClick={() => setShowAll(true)}>
            Show {hidden} earlier message{hidden === 1 ? "" : "s"}
          </button>
        )}
        {messages.map((m, i) => i < hidden ? null : (
          <div key={i} className={`chat-msg chat-msg-${m.role}`}>
            {m.role === "assistant" ? (
              <ReactMarkdown remarkPlugins={[remarkGfm]}>{m.text}</ReactMarkdown>
            ) : (
              m.text
            )}
          </div>
        ))}
        {loading && <div className="chat-msg chat-msg-assistant">…</div>}
        <div ref={bottomRef} />
      </div>
      <form className="log-form" onSubmit={send}>
        <input
          className="log-input"
          value={input}
          onChange={e => setInput(e.target.value)}
          placeholder="How did I sleep last night?"
          maxLength={4000}
          disabled={loading}
          autoComplete="off"
        />
        <button className="log-btn" type="submit" disabled={loading || !input.trim()}>Ask</button>
      </form>
    </div>
  );
}

export function Settings() {
  const [kcalTarget, setKcalTarget] = useState("");
  const [nudgeTimes, setNudgeTimes] = useState("");
  const [heightCm, setHeightCm] = useState("");
  const [waistCm, setWaistCm] = useState("");
  const [latitude, setLatitude] = useState("");
  const [longitude, setLongitude] = useState("");
  const [goalName, setGoalName] = useState("");
  const [goalDate, setGoalDate] = useState("");
  const [goalDetails, setGoalDetails] = useState("");
  const [coachNotes, setCoachNotes] = useState("");
  const [locating, setLocating] = useState(false);
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState(null);

  const applyProfile = (p) => {
    setKcalTarget(String(p.kcal_target || 2000));
    setNudgeTimes((p.nudge_times || []).join(", "));
    setHeightCm(p.height_cm ? String(p.height_cm) : "");
    setWaistCm(p.waist_cm ? String(p.waist_cm) : "");
    setLatitude(p.latitude != null ? String(p.latitude) : "");
    setLongitude(p.longitude != null ? String(p.longitude) : "");
    setGoalName(p.goal_name || "");
    setGoalDate(p.goal_date || "");
    setGoalDetails(p.goal_details || "");
    setCoachNotes(p.coach_notes || "");
    setSaved(p);
  };

  const useMyLocation = () => {
    if (!navigator.geolocation) return;
    setLocating(true);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        setLatitude(String(pos.coords.latitude.toFixed(4)));
        setLongitude(String(pos.coords.longitude.toFixed(4)));
        setLocating(false);
      },
      () => setLocating(false),
      { timeout: 10000 }
    );
  };

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    getProfile().then(p => { if (!cancelled) applyProfile(p); }).catch(() => {});
    return () => { cancelled = true; };
  }, [open]);

  useEffect(() => {
    let cancelled = false;
    getProfile().then(p => { if (!cancelled) setSaved(p); }).catch(() => {});
    return () => { cancelled = true; };
  }, []);

  const save = async (e) => {
    e.preventDefault();
    setLoading(true);
    try {
      const times = nudgeTimes.split(",").map(t => t.trim()).filter(Boolean);
      const updates = {
        kcal_target: parseInt(kcalTarget),
        nudge_times: times,
        ...(heightCm ? { height_cm: parseInt(heightCm) } : {}),
        ...(waistCm ? { waist_cm: parseInt(waistCm) } : {}),
        ...(latitude ? { latitude: parseFloat(latitude) } : {}),
        ...(longitude ? { longitude: parseFloat(longitude) } : {}),
        // Always sent so that emptying a field clears the goal.
        goal_name: goalName.trim(),
        goal_date: goalDate,
        goal_details: goalDetails.trim(),
        coach_notes: coachNotes.trim(),
      };
      const saved = await updateProfile(updates);
      applyProfile(saved);
      setOpen(false);
    } catch {
      // leave open on error
    } finally {
      setLoading(false);
    }
  };

  return (
    <div style={{padding:"16px 20px",borderTop:"1px solid var(--border)"}}>
      <div style={{display:"flex",alignItems:"center",justifyContent:"space-between"}}>
        <div>
          <p style={{fontSize:"13px",color:"var(--muted)",fontWeight:500}}>Settings</p>
          {saved && !open && (
            <p style={{fontSize:"12px",color:"var(--muted)",marginTop:"2px"}}>
              {saved.kcal_target} kcal
              {saved.height_cm ? ` · ${saved.height_cm}cm` : ""}
              {saved.waist_cm ? ` · waist ${saved.waist_cm}cm` : ""}
              {" · nudges "}{(saved.nudge_times || []).join(", ")}
            </p>
          )}
          {saved && !open && saved.goal_name && saved.goal_date && (
            <p style={{fontSize:"12px",color:"var(--muted)",marginTop:"2px"}}>
              Goal: {saved.goal_name} · {saved.goal_date}
            </p>
          )}
        </div>
        <button className="push-btn" onClick={() => setOpen(o => !o)}>
          {open ? "Cancel" : "Edit"}
        </button>
      </div>
      {open && (
        <>
        <form onSubmit={save} style={{display:"flex",flexDirection:"column",gap:"10px",marginTop:"12px"}}>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Daily kcal target
            <input className="log-input" type="number" value={kcalTarget}
              onChange={e => setKcalTarget(e.target.value)}
              style={{display:"block",width:"100%",marginTop:"4px"}} min="500" max="6000" />
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Height (cm)
            <input className="log-input" type="number" value={heightCm}
              onChange={e => setHeightCm(e.target.value)}
              style={{display:"block",width:"100%",marginTop:"4px"}} min="100" max="250"
              placeholder="e.g. 178" />
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Waist (cm)
            <input className="log-input" type="number" value={waistCm}
              onChange={e => setWaistCm(e.target.value)}
              style={{display:"block",width:"100%",marginTop:"4px"}} min="50" max="200"
              placeholder="e.g. 82" />
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Nudge times (comma-separated)
            <input className="log-input" type="text" value={nudgeTimes}
              onChange={e => setNudgeTimes(e.target.value)}
              style={{display:"block",width:"100%",marginTop:"4px"}}
              placeholder="08:00, 13:00, 15:00, 20:00" />
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Location (for the cycling forecast)
            <div style={{display:"flex",gap:"6px",marginTop:"4px"}}>
              <input className="log-input" type="number" step="any" value={latitude}
                onChange={e => setLatitude(e.target.value)}
                style={{flex:1}} placeholder="Latitude" />
              <input className="log-input" type="number" step="any" value={longitude}
                onChange={e => setLongitude(e.target.value)}
                style={{flex:1}} placeholder="Longitude" />
            </div>
            <button type="button" className="link-btn" style={{marginTop:"4px"}}
              onClick={useMyLocation} disabled={locating}>
              {locating ? "Locating…" : "Use my location"}
            </button>
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Training goal
            <input className="log-input" type="text" value={goalName}
              onChange={e => setGoalName(e.target.value)} maxLength={120}
              style={{display:"block",width:"100%",marginTop:"4px"}}
              placeholder="e.g. Spring sportive or tour" />
            <input className="log-input" type="date" value={goalDate}
              onChange={e => setGoalDate(e.target.value)}
              style={{display:"block",width:"100%",marginTop:"6px"}} />
            <textarea className="log-input" value={goalDetails}
              onChange={e => setGoalDetails(e.target.value)} maxLength={500} rows={3}
              style={{display:"block",width:"100%",marginTop:"6px"}}
              placeholder="Distance, climbing, what you're aiming for" />
          </label>
          <label style={{fontSize:"13px",color:"var(--text)"}}>
            Notes about me
            <textarea className="log-input" value={coachNotes}
              onChange={e => setCoachNotes(e.target.value)} maxLength={1000} rows={4}
              style={{display:"block",width:"100%",marginTop:"4px"}} />
            <span style={{display:"flex",justifyContent:"space-between",gap:"8px",fontSize:"11px",color:"var(--muted)",marginTop:"2px"}}>
              <span>Anything your advisor should know: strengths, weaknesses, injuries, kit, what you want from the plan</span>
              <span>{coachNotes.length} / 1000</span>
            </span>
          </label>
          <button className="log-btn" type="submit" disabled={loading}>
            {loading ? "Saving…" : "Save"}
          </button>
        </form>
        <GarminConnect nested />
        <McpKey nested />
        </>
      )}
    </div>
  );
}

function GarminConnect({ nested = false }) {
  const [token, setToken] = useState(null);
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);

  const generate = async () => {
    setLoading(true);
    try {
      const { token: t } = await createGarminUploadToken();
      setToken(t);
    } finally {
      setLoading(false);
    }
  };

  const copy = () => {
    navigator.clipboard.writeText(
      `cd E:\\code\\garmin && .\\garmin-upload-tokens.ps1 -UploadToken "${token}"`
    );
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div style={nested ? {marginTop:"12px",paddingTop:"12px",borderTop:"1px solid var(--border)"} : {padding:"16px 20px",borderTop:"1px solid var(--border)"}}>
      <p style={{fontSize:"13px",color:"var(--muted)",marginBottom:"10px"}}>
        Connect your Garmin to enable activity-aware advice.
      </p>
      {!token ? (
        <button className="push-btn" onClick={generate} disabled={loading}>
          {loading ? "Generating…" : "Connect Garmin"}
        </button>
      ) : (
        <div>
          <p style={{fontSize:"12px",color:"var(--muted)",marginBottom:"6px"}}>
            Run this command on your desktop (valid 15 min):
          </p>
          <code style={{fontSize:"11px",background:"var(--surface)",padding:"8px",borderRadius:"6px",display:"block",wordBreak:"break-all",color:"var(--accent)"}}>
            .\garmin-upload-tokens.ps1 -UploadToken "{token}"
          </code>
          <button className="push-btn" style={{marginTop:"8px"}} onClick={copy}>
            {copied ? "Copied!" : "Copy command"}
          </button>
        </div>
      )}
    </div>
  );
}

// The key is held in component state only: shown once (never rendered as
// text), copied via the clipboard, and cleared on Done or after a minute.
export function McpKey({ nested = false }) {
  const [step, setStep] = useState("idle"); // idle | confirm | ready
  const [key, setKey] = useState(null);
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState(null);

  const clear = () => {
    setKey(null);
    setStep("idle");
    setCopied(false);
  };

  useEffect(() => {
    if (step !== "ready") return;
    const t = setTimeout(clear, 60000);
    return () => clearTimeout(t);
  }, [step]);

  const generate = async () => {
    setLoading(true);
    setError(null);
    try {
      const { key: k } = await createMcpKey();
      setKey(k);
      setStep("ready");
    } catch {
      setError("Could not generate a key. Try again.");
      setStep("idle");
    } finally {
      setLoading(false);
    }
  };

  const copy = async () => {
    await navigator.clipboard.writeText(key);
    setCopied(true);
  };

  return (
    <div style={nested ? {marginTop:"12px",paddingTop:"12px",borderTop:"1px solid var(--border)"} : {padding:"16px 20px",borderTop:"1px solid var(--border)"}}>
      <p style={{fontSize:"13px",color:"var(--muted)",marginBottom:"10px"}}>
        MCP key for connecting Claude to your Garmin data.
      </p>
      {step === "idle" && (
        <button className="push-btn" onClick={() => setStep("confirm")}>Generate MCP key</button>
      )}
      {step === "confirm" && (
        <div>
          <p style={{fontSize:"12px",color:"var(--muted)",marginBottom:"6px"}}>
            This replaces your current key. Anything using the old one stops working.
          </p>
          <button className="push-btn" onClick={generate} disabled={loading}>
            {loading ? "Generating…" : "Replace key"}
          </button>{" "}
          <button className="link-btn" onClick={clear}>Cancel</button>
        </div>
      )}
      {step === "ready" && (
        <div>
          <p style={{fontSize:"12px",color:"var(--muted)",marginBottom:"6px"}}>
            Key ready. Copy it now: it is shown once and clears in a minute. Send it as the X-MCP-Key header.
          </p>
          <button className="push-btn" onClick={copy}>{copied ? "Copied!" : "Copy key"}</button>{" "}
          <button className="link-btn" onClick={clear}>Done</button>
        </div>
      )}
      {error && <p role="alert" style={{fontSize:"12px",color:"var(--danger, #c0392b)",marginTop:"6px"}}>{error}</p>}
    </div>
  );
}

function AccessDenied() {
  const [status, setStatus] = useState("idle"); // idle | sending | sent | error

  const handleRequest = async () => {
    setStatus("sending");
    try {
      await requestAccess();
      setStatus("sent");
    } catch {
      setStatus("error");
    }
  };

  return (
    <div className="signin">
      <h1 className="wordmark">fuel</h1>
      <div style={{textAlign:"center",maxWidth:"280px"}}>
        <p style={{fontSize:"18px",fontWeight:600,color:"var(--text)",marginBottom:"10px"}}>Access denied</p>
        <p style={{fontSize:"14px",color:"var(--muted)",lineHeight:1.6}}>
          This app is invite-only. Your account isn't on the access list.
        </p>
        {status === "sent" ? (
          <p style={{fontSize:"13px",color:"var(--muted)",marginTop:"16px"}}>
            Request sent — you'll get access once it's approved.
          </p>
        ) : (
          <>
            <button
              className="push-btn"
              style={{marginTop:"16px"}}
              disabled={status === "sending"}
              onClick={handleRequest}
            >
              {status === "sending" ? "Sending…" : "Request access"}
            </button>
            {status === "error" && (
              <p className="error-banner" style={{marginTop:"8px"}}>Couldn't send the request. Try again.</p>
            )}
          </>
        )}
      </div>
      <button className="push-btn" onClick={() => { signOutUser(); window.location.reload(); }}>
        Sign out
      </button>
    </div>
  );
}

const RESEND_COOLDOWN_S = 30;

function VerifyEmail({ email, onVerified }) {
  const [cooldown, setCooldown] = useState(0);
  const [sending, setSending] = useState(false);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setTimeout(() => setCooldown(c => c - 1), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  const handleResend = async () => {
    setSending(true);
    setError(null);
    setNotice(null);
    try {
      await sendVerificationEmail();
      setNotice("Email sent. Check your inbox (and spam).");
      setCooldown(RESEND_COOLDOWN_S);
    } catch (err) {
      if (err?.code === "auth/too-many-requests") {
        setError("Too many requests. Wait a few minutes and try again.");
        setCooldown(RESEND_COOLDOWN_S);
      } else {
        setError("Couldn't send the email. Try again.");
      }
    } finally {
      setSending(false);
    }
  };

  const handleContinue = async () => {
    setChecking(true);
    setError(null);
    setNotice(null);
    try {
      const verified = await refreshEmailVerified();
      if (verified) onVerified();
      else setError("Not verified yet. Open the link in the email, then try again.");
    } catch {
      setError("Couldn't check your email status. Try again.");
    } finally {
      setChecking(false);
    }
  };

  return (
    <div className="signin">
      <h1 className="wordmark">fuel</h1>
      <div style={{textAlign:"center",maxWidth:"280px"}}>
        <p style={{fontSize:"18px",fontWeight:600,color:"var(--text)",marginBottom:"10px"}}>Verify your email</p>
        <p style={{fontSize:"14px",color:"var(--muted)",lineHeight:1.6}}>
          We sent a verification link to {email}. Open it, then come back here.
        </p>
        <button className="push-btn" style={{marginTop:"16px"}} disabled={checking} onClick={handleContinue}>
          {checking ? "Checking…" : "I've verified, continue"}
        </button>
        <div style={{marginTop:"8px"}}>
          <button className="push-btn" disabled={sending || cooldown > 0} onClick={handleResend}>
            {cooldown > 0 ? `Resend email (${cooldown}s)` : sending ? "Sending…" : "Resend email"}
          </button>
        </div>
        {notice && <p style={{fontSize:"13px",color:"var(--muted)",marginTop:"12px"}}>{notice}</p>}
        {error && <p className="error-banner" style={{marginTop:"8px"}}>{error}</p>}
      </div>
      <button className="push-btn" onClick={() => { signOutUser(); window.location.reload(); }}>
        Sign out
      </button>
    </div>
  );
}

function SignIn() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [mode, setMode] = useState("signin"); // signin | register
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  const handleEmail = async (e) => {
    e.preventDefault();
    setLoading(true);
    setError(null);
    try {
      if (mode === "register") await registerWithEmail(email, password);
      else await signInWithEmail(email, password);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="signin">
      <h1 className="wordmark">fuel</h1>
      <button className="google-btn" onClick={() => signInWithGoogle().catch(e => setError(e.message))}>
        Sign in with Google
      </button>
      <div className="divider">or</div>
      <form onSubmit={handleEmail}>
        <input type="email" placeholder="Email" value={email} onChange={e => setEmail(e.target.value)} required />
        <input type="password" placeholder="Password" value={password} onChange={e => setPassword(e.target.value)} required />
        <button type="submit" disabled={loading}>{mode === "register" ? "Register" : "Sign in"}</button>
      </form>
      <button className="link-btn" onClick={() => setMode(mode === "signin" ? "register" : "signin")}>
        {mode === "signin" ? "Create an account" : "Already have an account?"}
      </button>
      {error && <p className="error-banner">{error}</p>}
    </div>
  );
}

export function LineChart({ data, unit = "", color = "var(--accent)", label = "Chart" }) {
  const pts = (data || [])
    .map(d => ({ t: new Date(`${String(d.date).slice(0, 10)}T00:00:00`).getTime(), y: d.y, date: d.date }))
    .filter(d => Number.isFinite(d.t) && Number.isFinite(d.y))
    .sort((a, b) => a.t - b.t);
  if (pts.length < 2) {
    return <p style={{fontSize:"12px",color:"var(--muted)"}}>Not enough data yet.</p>;
  }
  const W = 320, H = 150;
  const m = { l: 40, r: 14, t: 12, b: 24 };
  const { ticks, lo, hi, decimals } = niceTicks(
    Math.min(...pts.map(p => p.y)), Math.max(...pts.map(p => p.y)));
  const t0 = pts[0].t, t1 = pts[pts.length - 1].t;
  const x = t => m.l + ((t - t0) / (t1 - t0 || 1)) * (W - m.l - m.r);
  const y = v => m.t + (1 - (v - lo) / (hi - lo || 1)) * (H - m.t - m.b);
  const line = pts.map(p => `${x(p.t).toFixed(1)},${y(p.y).toFixed(1)}`).join(" ");
  const last = pts[pts.length - 1];
  const mid = pts[Math.floor((pts.length - 1) / 2)];
  const xLabels = [
    { p: pts[0], anchor: "start" },
    ...(pts.length > 2 && mid.t !== t0 && mid.t !== t1 ? [{ p: mid, anchor: "middle" }] : []),
    { p: last, anchor: "end" },
  ];
  const txt = { fontSize: 10, fill: "var(--muted)", fontVariantNumeric: "tabular-nums" };
  const fmt = v => v.toFixed(decimals);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img"
      aria-label={`${label}: ${fmt(pts[0].y)}${unit} on ${shortDate(pts[0].date)} to ${fmt(last.y)}${unit} on ${shortDate(last.date)}`}
      style={{display:"block",maxWidth:"100%"}}>
      {ticks.map(v => (
        <g key={v}>
          <line x1={m.l} x2={W - m.r} y1={y(v)} y2={y(v)} style={{stroke:"var(--border)"}} strokeWidth="1" />
          <text x={m.l - 6} y={y(v) + 3} textAnchor="end" style={txt}>{fmt(v)}</text>
        </g>
      ))}
      {xLabels.map(({ p, anchor }) => (
        <text key={p.t} x={x(p.t)} y={H - 6} textAnchor={anchor} style={txt}>{shortDate(p.date)}</text>
      ))}
      <polyline points={line} fill="none" style={{stroke:color}} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
      {pts.map(p => (
        <circle key={p.t} cx={x(p.t)} cy={y(p.y)} r={p === last ? 3.5 : 2} style={{fill:color}}>
          <title>{`${shortDate(p.date)}: ${fmt(p.y)}${unit}`}</title>
        </circle>
      ))}
    </svg>
  );
}

function DayCard({ day, best, onClick }) {
  return (
    <div
      onClick={onClick}
      style={{
        minWidth:"76px",padding:"10px 8px",borderRadius:"var(--radius)",textAlign:"center",flexShrink:0,
        background: best ? "var(--ok-dim)" : "var(--surface)",
        border: `1px solid ${best ? "var(--ok)" : "var(--border)"}`,
        cursor: "pointer",
      }}>
      <p style={{fontSize:"11px",color:"var(--muted)"}}>{formatDate(day.date)}</p>
      <p style={{fontSize:"20px",margin:"4px 0"}}>{day.rideable ? "🚴" : "🌧"}</p>
      <p style={{fontSize:"11px",color:"var(--text)"}}>{Math.round(day.temp_max_c)}°</p>
      <p style={{fontSize:"10px",color:"var(--muted)"}}>{Math.round(day.max_wind_mph)}mph wind</p>
      {day.best_window ? (
        <p style={{fontSize:"10px",color: best ? "var(--ok)" : "var(--text)",marginTop:"2px"}}>{formatWindow(day.best_window)}</p>
      ) : !day.rideable && day.hourly?.length >= 12 ? (
        <p style={{fontSize:"10px",color:"var(--muted)",marginTop:"2px"}}>no window</p>
      ) : null}
      {day.is_today && day.readiness && (
        <p style={{fontSize:"10px",color:"var(--accent)",marginTop:"2px"}}>{day.readiness.label}</p>
      )}
    </div>
  );
}

function WeatherDetailModal({ day, onClose }) {
  if (!day) return null;
  return (
    <div
      onClick={onClose}
      style={{
        position:"fixed",inset:0,background:"rgba(0,0,0,0.5)",
        display:"flex",alignItems:"flex-end",justifyContent:"center",zIndex:50,
      }}>
      <div
        onClick={e => e.stopPropagation()}
        style={{
          background:"var(--surface)",borderTop:"1px solid var(--border)",
          borderRadius:"var(--radius) var(--radius) 0 0",padding:"16px 20px",
          width:"100%",maxWidth:"480px",maxHeight:"70vh",overflowY:"auto",
        }}>
        <div style={{display:"flex",justifyContent:"space-between",alignItems:"center",marginBottom:"8px"}}>
          <h2 style={{fontSize:"15px",color:"var(--text)"}}>{formatDate(day.date)}</h2>
          <button onClick={onClose} className="link-btn" style={{fontSize:"13px"}}>Close</button>
        </div>
        <p style={{fontSize:"12px",color:"var(--muted)",marginBottom:"10px"}}>
          {day.condition} · {Math.round(day.temp_min_c)}°–{Math.round(day.temp_max_c)}° · {Math.round(day.max_wind_mph)}mph {day.wind_direction}
        </p>
        {day.ride_windows?.length ? (
          <p style={{fontSize:"12px",color:"var(--ok)",marginBottom:"10px"}}>
            Ride: {day.ride_windows.map(formatWindow).join(" or ")}
          </p>
        ) : day.hourly?.length >= 12 ? (
          <p style={{fontSize:"12px",color:"var(--over)",marginBottom:"10px"}}>
            No good window to ride today.
          </p>
        ) : null}
        {day.hourly?.length ? (
          <div>
            {day.hourly.map(h => {
              const inBest = (day.ride_windows || []).some(w => inWindow(h.time, w));
              return (
                <div key={h.time} style={{
                  display:"flex",justifyContent:"space-between",alignItems:"center",
                  padding:"6px 4px",borderBottom:"1px solid var(--border)",fontSize:"12px",gap:"10px",
                  background: inBest ? "var(--ok-dim)" : "transparent",
                }}>
                  <span title={h.ride_rating} style={{width:"8px",height:"8px",borderRadius:"50%",flexShrink:0,
                    background: RATING_COLOR[h.ride_rating] || "var(--border)"}} />
                  <span style={{color:"var(--muted)",minWidth:"42px"}}>{h.time}</span>
                  <span style={{color:"var(--text)",flex:1}}>
                    {h.condition}{h.surface_wet && !(h.precipitation_mm > 0) ? " · damp roads" : ""}
                  </span>
                  <span style={{color:"var(--text)"}}>{Math.round(h.temp_c)}°</span>
                  <span style={{color:"var(--muted)"}}>
                    {h.precipitation_mm > 0 ? `${h.precipitation_mm}mm` : `${Math.round(h.precipitation_chance_pct)}%💧`}
                  </span>
                  <span style={{color:"var(--muted)"}}>{Math.round(h.wind_mph)}mph</span>
                </div>
              );
            })}
          </div>
        ) : (
          <p style={{fontSize:"13px",color:"var(--muted)"}}>No hourly breakdown available.</p>
        )}
      </div>
    </div>
  );
}

function RideRow({ ride }) {
  return (
    <a
      href={ride.activity_id ? `https://connect.garmin.com/modern/activity/${ride.activity_id}` : undefined}
      target="_blank"
      rel="noopener noreferrer"
      style={{
        display:"flex",justifyContent:"space-between",alignItems:"center",
        padding:"10px 0",borderBottom:"1px solid var(--border)",gap:"12px",
        textDecoration:"none",color:"inherit",
      }}>
      <div>
        <p style={{fontSize:"13px",color:"var(--text)"}}>{ride.name || "Ride"}</p>
        <p style={{fontSize:"11px",color:"var(--muted)"}}>{formatDate(ride.date)}</p>
      </div>
      <div style={{textAlign:"right",flexShrink:0}}>
        <p style={{fontSize:"13px",color:"var(--text)"}}>
          {ride.distance_km ? `${ride.distance_km}km` : "—"} · {ride.duration_min}min
        </p>
        <p style={{fontSize:"11px",color:"var(--muted)"}}>
          {ride.avg_power_w ? `${Math.round(ride.avg_power_w)}W avg` : ride.avg_hr_bpm ? `${Math.round(ride.avg_hr_bpm)}bpm avg` : ""}
        </p>
      </div>
    </a>
  );
}

// Wet road rides are worse than wet MTB rides, so the same forecast reads
// differently by ride type. Saved per device.
export function RidePrefs({ rideType, minHours, onChange }) {
  const seg = (active) => `push-btn${active ? " active" : ""}`;
  return (
    <div style={{display:"flex",gap:"6px",flexWrap:"wrap",alignItems:"center",marginBottom:"10px"}}>
      <div role="group" aria-label="Ride type" style={{display:"flex",gap:"4px"}}>
        {RIDE_TYPES.map(t => (
          <button key={t.id} type="button" className={seg(rideType === t.id)}
            aria-pressed={rideType === t.id}
            onClick={() => onChange({ rideType: t.id, minHours })}>{t.label}</button>
        ))}
      </div>
      <div role="group" aria-label="Ride length" style={{display:"flex",gap:"4px",alignItems:"center"}}>
        <span style={{fontSize:"12px",color:"var(--muted)"}}>at least</span>
        {RIDE_LENGTHS.map(h => (
          <button key={h} type="button" className={seg(minHours === h)}
            aria-pressed={minHours === h}
            onClick={() => onChange({ rideType, minHours: h })}>{h}h</button>
        ))}
      </div>
    </div>
  );
}

export function BestTimes({ windows, onPick }) {
  if (!windows?.length) return null;
  return (
    <div style={{marginBottom:"12px"}}>
      {windows.map(w => (
        <button key={`${w.date}${w.start}`} type="button" onClick={() => onPick?.(w.date)}
          className="link-btn"
          style={{display:"flex",gap:"10px",width:"100%",textAlign:"left",padding:"6px 0",
            borderBottom:"1px solid var(--border)",fontSize:"13px",alignItems:"baseline"}}>
          <span style={{color:"var(--text)",minWidth:"84px"}}>{formatDate(w.date)}</span>
          <span style={{color:"var(--ok)",fontWeight:600}}>{formatWindow(w)}</span>
          <span style={{color:"var(--muted)",fontSize:"12px"}}>
            {Math.round(w.avg_temp_c)}° · {Math.round(w.max_wind_mph)}mph · {w.total_precip_mm > 0 ? `${w.total_precip_mm}mm` : "dry"}
          </span>
        </button>
      ))}
    </div>
  );
}

const SECTIONS_KEY = "fuel.rideSections";

function loadClosed() {
  try {
    const v = JSON.parse(localStorage.getItem(SECTIONS_KEY));
    return Array.isArray(v) ? v : [];
  } catch { return []; }
}

export function CollapsibleSection({ id, title, children }) {
  const [open, setOpen] = useState(() => !loadClosed().includes(id));
  const toggle = () => {
    const next = !open;
    setOpen(next);
    try {
      const closed = loadClosed().filter(x => x !== id);
      localStorage.setItem(SECTIONS_KEY, JSON.stringify(next ? closed : [...closed, id]));
    } catch { /* storage unavailable: still toggles for this visit */ }
  };
  return (
    <section>
      <button
        type="button"
        onClick={toggle}
        aria-expanded={open}
        style={{display:"flex",alignItems:"center",gap:"6px",width:"100%",background:"none",border:"none",padding:0,marginBottom:open?"10px":0,cursor:"pointer",fontSize:"14px",fontWeight:600,color:"var(--muted)",textAlign:"left"}}
      >
        <span aria-hidden="true" style={{display:"inline-block",width:"12px"}}>{open ? "▾" : "▸"}</span>
        {title}
      </button>
      {open && children}
    </section>
  );
}

// Power curve: best 5 s / 1 min / 5 min / 20 min / 60 min efforts. An uncached
// request only analyses a bounded number of rides and answers complete:false,
// so this keeps asking (capped, cancellable) until the backend says complete.
export function PowerCurve() {
  const [prefs, setPrefs] = useState(loadPowerPrefs);
  const [data, setData] = useState(null);
  const [status, setStatus] = useState("loading"); // loading | done | capped | limited | error
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0); // bump to restart the loop

  const changePrefs = (next) => {
    setPrefs(next);
    savePowerPrefs(next);
  };

  useEffect(() => {
    let cancelled = false;
    let timer = null;
    const sleep = (ms) => new Promise((resolve) => { timer = setTimeout(resolve, ms); });
    setData(null);
    setError(null);
    setStatus("loading");
    (async () => {
      let calls = 0;
      let busyRetries = 0;
      while (!cancelled) {
        calls += 1;
        let r;
        try {
          r = await getPowerCurve(prefs.days, prefs.indoor);
        } catch (e) {
          if (cancelled) return;
          const msg = e?.message || "";
          // 429: another request holds the decode slot, so wait and try again.
          if (msg.startsWith("429") && busyRetries < MAX_POWER_429_RETRIES && calls < MAX_POWER_CALLS) {
            busyRetries += 1;
            await sleep(POWER_RETRY_MS);
            continue;
          }
          setError(msg.startsWith("502") ? "Garmin is unavailable right now." : msg || "Request failed.");
          setStatus("error");
          return;
        }
        if (cancelled) return;
        setData(r);
        if (r.rate_limited || r.throttled) { setStatus("limited"); return; }
        if (r.complete) { setStatus("done"); return; }
        if (calls >= MAX_POWER_CALLS) { setStatus("capped"); return; }
      }
    })();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [prefs.days, prefs.indoor, attempt]);

  const seg = (active) => `push-btn${active ? " active" : ""}`;
  const retry = () => setAttempt((n) => n + 1);
  const muted = { fontSize: "12px", color: "var(--muted)" };

  const current = data?.current || {};
  const hasWeight = data?.weight_kg != null;
  const maxWatts = Math.max(0, ...POWER_DURATIONS.map((d) => current[d.key]?.watts || 0));
  const hasEfforts = maxWatts > 0;
  const ftp = data?.ftp;
  const skipped = data?.rides?.without_power;

  return (
    <div>
      <div style={{display:"flex",gap:"6px",flexWrap:"wrap",alignItems:"center",marginBottom:"10px"}}>
        <div role="group" aria-label="Indoor filter" style={{display:"flex",gap:"4px"}}>
          {POWER_INDOOR.map((o) => (
            <button key={o.id} type="button" className={seg(prefs.indoor === o.id)}
              aria-pressed={prefs.indoor === o.id}
              onClick={() => changePrefs({ ...prefs, indoor: o.id })}>{o.label}</button>
          ))}
        </div>
        <div role="group" aria-label="Period" style={{display:"flex",gap:"4px"}}>
          {POWER_PERIODS.map((d) => (
            <button key={d} type="button" className={seg(prefs.days === d)}
              aria-pressed={prefs.days === d}
              onClick={() => changePrefs({ ...prefs, days: d })}>{d}d</button>
          ))}
        </div>
      </div>

      {status === "error" && (
        <p role="alert" style={{fontSize:"13px",color:"var(--over)",marginBottom:"8px"}}>
          Couldn't load power data. {error}{" "}
          <button type="button" className="link-btn" onClick={retry}>Retry</button>
        </p>
      )}
      {status === "loading" && !data && <p style={{fontSize:"13px",color:"var(--muted)"}}>Analysing your rides… the first load takes a minute or two (each ride is analysed once, then remembered). Results appear as they come in.</p>}
      {data && (status === "loading" || status === "capped" || (status === "limited" && !data.complete)) && data.pending_rides > 0 && (
        <p role="status" style={{...muted,marginBottom:"8px"}}>
          {status === "loading" && <>Analysing rides… {data.pending_rides} left</>}
          {status === "capped" && (
            <>Still analysing, {data.pending_rides} left.{" "}
              <button type="button" className="link-btn" onClick={retry}>Continue</button></>
          )}
          {status === "limited" && <>{data.pending_rides} rides not analysed yet.</>}
        </p>
      )}
      {status === "limited" && (
        <p role="status" style={{fontSize:"13px",color:"var(--warn)",marginBottom:"8px"}}>
          {limitNote(data)}{" "}
          <button type="button" className="link-btn" onClick={retry}>Try again later</button>
        </p>
      )}

      {data && !hasEfforts && status !== "loading" && (
        <p style={{fontSize:"13px",color:"var(--muted)"}}>
          Not enough data yet. Rides with a power meter will appear here once analysed.
        </p>
      )}

      {data && (hasEfforts || status === "loading") && (
        <div style={{overflowX:"auto"}}>
          <table className="power-table">
            <thead>
              <tr>
                <th scope="col">Duration</th>
                <th scope="col">Best</th>
                {hasWeight && <th scope="col">W/kg</th>}
                <th scope="col"><span className="sr-only">Relative size</span></th>
                <th scope="col">vs previous</th>
                <th scope="col">Ride</th>
              </tr>
            </thead>
            <tbody>
              {POWER_DURATIONS.map((d) => {
                const e = current[d.key];
                const ch = formatChange(data.change?.[d.key]);
                return (
                  <tr key={d.key}>
                    <th scope="row">{d.label}</th>
                    {e ? (
                      <>
                        <td className="power-num">{e.watts}</td>
                        {hasWeight && <td className="power-num">{e.w_per_kg != null ? e.w_per_kg.toFixed(2) : "\u2014"}</td>}
                        <td aria-hidden="true">
                          <div className="power-bar"><div style={{width:`${barPercent(e.watts, maxWatts)}%`}} /></div>
                        </td>
                        <td>
                          {ch ? (
                            <span className={`power-change ${ch.dir}`}>
                              <span aria-hidden="true">{ch.dir === "up" ? "▲" : ch.dir === "down" ? "▼" : "▬"}</span> {ch.text}
                            </span>
                          ) : <span style={muted}>{"\u2014"}</span>}
                        </td>
                        <td className="power-ride">
                          <span style={muted}>{e.date}</span>{" "}
                          <span title={e.name}>{e.name && e.name.length > 22 ? `${e.name.slice(0, 21)}…` : e.name}</span>
                          {e.indoor && <>{" "}<span className="dup-badge">indoor</span></>}
                        </td>
                      </>
                    ) : (
                      <>
                        <td className="power-num">{"\u2014"}</td>
                        {hasWeight && <td className="power-num">{"\u2014"}</td>}
                        <td aria-hidden="true" />
                        <td colSpan={2} style={muted}>no effort</td>
                      </>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {ftp?.estimate_w != null && (
        <div className="power-ftp">
          <div>
            <div style={muted}>Estimated FTP</div>
            <div className="power-ftp-num">{Math.round(ftp.estimate_w)} W</div>
            {ftp.estimate_w_per_kg != null && <div style={muted}>{ftp.estimate_w_per_kg.toFixed(2)} W/kg</div>}
            <div style={muted}>{ftp.basis}</div>
          </div>
          <div>
            <div style={muted}>Garmin FTP</div>
            {ftp.garmin_ftp_w != null ? (
              <>
                <div className="power-ftp-num">{Math.round(ftp.garmin_ftp_w)} W</div>
                {ftp.garmin_ftp_w_per_kg != null && <div style={muted}>{ftp.garmin_ftp_w_per_kg.toFixed(2)} W/kg</div>}
              </>
            ) : <div style={muted}>not set</div>}
          </div>
        </div>
      )}
      {ftp?.estimate_w != null && (
        <p style={{...muted,marginTop:"6px"}}>
          The estimate is a floor worked out from your best 20-minute effort, not a test result.
          {ftp.note ? ` ${ftp.note}` : ""}
        </p>
      )}

      {skipped > 0 && (
        <p style={{...muted,marginTop:"6px"}}>{skipped} {skipped === 1 ? "ride" : "rides"} skipped (no power data)</p>
      )}
      {data?.notes?.length > 0 && (
        <details style={{...muted,marginTop:"6px"}}>
          <summary style={{cursor:"pointer"}}>About these numbers</summary>
          <ul style={{margin:"6px 0 0 18px"}}>
            {data.notes.map((n, i) => <li key={i}>{n}</li>)}
          </ul>
        </details>
      )}
    </div>
  );
}

export function CyclingProgress() {
  const [forecast, setForecast] = useState(null);
  const [forecastError, setForecastError] = useState(null);
  const [progression, setProgression] = useState(null);
  const [loading, setLoading] = useState(true);
  const [selectedDay, setSelectedDay] = useState(null);
  const [prefs, setPrefs] = useState(loadRidePrefs);

  const changePrefs = (next) => {
    setPrefs(next);
    saveRidePrefs(next);
  };

  useEffect(() => {
    let cancelled = false;
    getProgression()
      .catch(() => ({ vo2max: [], weight_trend: [] }))
      .then(p => { if (!cancelled) setProgression(p); });
    return () => { cancelled = true; };
  }, []);

  // Refetch when the ride type or length changes: the ratings depend on both.
  useEffect(() => {
    let cancelled = false;
    getCyclingForecast(prefs.rideType, prefs.minHours)
      .catch(e => ({ error: e.message }))
      .then(f => {
        if (cancelled) return;
        if (f.error) { setForecastError(f.error); setForecast(null); }
        else { setForecastError(null); setForecast(f); }
        setLoading(false);
      });
    return () => { cancelled = true; };
  }, [prefs.rideType, prefs.minHours]);

  if (loading) return <p className="empty">Loading…</p>;

  const vo2Points = (progression?.vo2max || [])
    .filter(d => d.vo2max != null)
    .map(d => ({ date: d.date, y: d.vo2max }));
  const weightPoints = (progression?.weight_trend || [])
    .filter(d => d.avg_weight_kg != null)
    .map(d => ({ date: d.week_end || d.week_start, y: d.avg_weight_kg }));
  const latestWeight = progression?.weight_trend?.length
    ? progression.weight_trend[progression.weight_trend.length - 1]
    : null;
  const latestVo2 = progression?.vo2max?.length
    ? [...progression.vo2max].reverse().find(d => d.vo2max != null)
    : null;

  const recentRides = progression?.recent_rides || [];

  return (
    <div style={{padding:"16px 20px",display:"flex",flexDirection:"column",gap:"24px"}}>
      <CollapsibleSection id="best" title="Best times to ride this week">
        <RidePrefs rideType={prefs.rideType} minHours={prefs.minHours} onChange={changePrefs} />
        {forecastError === "location_not_set" ? (
          <p style={{fontSize:"13px",color:"var(--muted)"}}>
            Set your location in Settings to see a cycling forecast.
          </p>
        ) : forecastError || !forecast ? (
          <p style={{fontSize:"13px",color:"var(--muted)"}}>Couldn't load the forecast.</p>
        ) : (
          <>
          <BestTimes windows={forecast.best_windows}
            onPick={date => setSelectedDay(forecast.days.find(d => d.date === date) || null)} />
          {!forecast.best_windows?.length && (
            <p style={{fontSize:"13px",color:"var(--muted)",marginBottom:"10px"}}>
              No {prefs.minHours}h+ window this week for a {prefs.rideType} ride. Try a shorter ride or a different type.
            </p>
          )}
          <div style={{display:"flex",gap:"8px",overflowX:"auto",paddingBottom:"4px"}}>
            {forecast.days.map(d => (
              <DayCard
                key={d.date}
                day={d}
                best={forecast.best_dates.includes(d.date)}
                onClick={() => setSelectedDay(d)}
              />
            ))}
          </div>
          </>
        )}
      </CollapsibleSection>

      <WeatherDetailModal day={selectedDay} onClose={() => setSelectedDay(null)} />

      <CollapsibleSection id="vo2" title="Fitness (VO2max)">
        <LineChart data={vo2Points} label="VO2max" />
        <p style={{fontSize:"12px",color:"var(--muted)",marginTop:"4px"}}>
          {latestVo2 ? `Latest: ${latestVo2.vo2max}` : "No VO2max data yet."}
        </p>
      </CollapsibleSection>

      <CollapsibleSection id="power" title="Power">
        <PowerCurve />
      </CollapsibleSection>

      <CollapsibleSection id="plan" title="Training plan">
        <TrainingPlan />
      </CollapsibleSection>

      <CollapsibleSection id="weight" title="Weight trend">
        <LineChart data={weightPoints} unit=" kg" color="var(--ok)" label="Weight" />
        <p style={{fontSize:"12px",color:"var(--muted)",marginTop:"4px"}}>
          {latestWeight
            ? `${latestWeight.avg_weight_kg}kg${
                latestWeight.change_from_prev_week_kg != null
                  ? ` · ${latestWeight.change_from_prev_week_kg > 0 ? "+" : ""}${latestWeight.change_from_prev_week_kg}kg vs last week`
                  : ""
              }`
            : "No weight data yet."}
        </p>
      </CollapsibleSection>

      <CollapsibleSection id="recent" title="Recent rides">
        {recentRides.length ? (
          <div>
            {recentRides.map(r => <RideRow key={r.activity_id} ride={r} />)}
          </div>
        ) : (
          <p style={{fontSize:"13px",color:"var(--muted)"}}>No recent rides found.</p>
        )}
      </CollapsibleSection>
    </div>
  );
}

function todayISO() {
  return new Date().toISOString().slice(0, 10);
}

function formatDate(iso) {
  if (iso === todayISO()) return "Today";
  const d = new Date(iso + "T12:00:00");
  return d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}

export default function App() {
  const user = useAuth();
  const [accessDenied, setAccessDenied] = useState(false);
  const [, setVerifiedTick] = useState(0); // Firebase mutates the user in place; this forces the re-render
  const [serverUnverified, setServerUnverified] = useState(false); // API said 403 "Email not verified"
  // Password accounts start unverified; the API refuses them (403), so don't call it.
  // `=== false` so Google users and a user object without the field are unaffected.
  const needsVerify = !!user && (user.emailVerified === false || serverUnverified);
  const [tab, setTab] = useState("food"); // food | chat
  const [viewDate, setViewDate] = useState(todayISO());
  const [input, setInput] = useState("");
  const [entries, setEntries] = useState([]);
  const [balance, setBalance] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const inputRef = useRef(null);
  const { state: pushState, subscribe, unsubscribe } = usePush();
  const isToday = viewDate === todayISO();

  const loadData = useCallback(async (date) => {
    try {
      const bal = await getBalance(date === todayISO() ? undefined : date);
      setEntries(bal.entries || []);
      setBalance(bal);
    } catch (e) {
      if (e.message === "ACCESS_DENIED") {
        setAccessDenied(true);
      } else if (e.message === "EMAIL_NOT_VERIFIED") {
        setServerUnverified(true); // e.g. a token minted before verification: refresh it on the verify screen
      } else {
        setError("Could not load data");
      }
    }
  }, []);

  useEffect(() => { if (user && !needsVerify) loadData(viewDate); }, [loadData, user, needsVerify, viewDate]);

  const shiftDate = (delta) => {
    const d = new Date(viewDate + "T12:00:00");
    d.setDate(d.getDate() + delta);
    const next = d.toISOString().slice(0, 10);
    if (next <= todayISO()) setViewDate(next);
  };

  const handleLog = async (e) => {
    e.preventDefault();
    if (!input.trim()) return;
    setLoading(true);
    setError(null);
    try {
      const newEntry = await logEntry(input.trim());
      setInput("");
      if (newEntry.type === "food") {
        setEntries(prev => [newEntry, ...prev]);
      }
      // Refresh balance in background — don't block on Garmin + Claude
      loadData(viewDate);
    } catch (e) {
      setError("Failed to log — try again");
    } finally {
      setLoading(false);
      inputRef.current?.focus();
    }
  };

  const handleDelete = async (id) => {
    setEntries(prev => prev.filter(e => e.id !== id));
    try {
      await deleteFood(id);
      loadData(viewDate);
    } catch (e) {
      setError("Could not remove entry");
    }
  };

  const totalKcal = entries.reduce((s, e) => s + e.kcal, 0);
  const manualActivities = balance?.manual_activities || [];

  const handleDeleteActivity = async (id) => {
    await deleteActivity(id);
    loadData(viewDate);
  };

  if (user === undefined) return <div className="app"><p style={{padding:"2rem"}}>Loading…</p></div>;
  if (accessDenied) return <AccessDenied />;
  if (user === null) return <SignIn />;
  if (needsVerify) return <VerifyEmail email={user.email} onVerified={() => { setServerUnverified(false); setVerifiedTick(t => t + 1); }} />;

  return (
    <div className="app">
      <header className="header">
        <div className="header-inner">
          <span className="wordmark">fuel</span>
          <div style={{display:"flex",gap:"0.5rem",alignItems:"center"}}>
            <button className={`push-btn${tab === "food" ? " active" : ""}`} onClick={() => setTab("food")}>Log</button>
            <button className={`push-btn${tab === "ride" ? " active" : ""}`} onClick={() => setTab("ride")}>Ride</button>
            <button className={`push-btn${tab === "chat" ? " active" : ""}`} onClick={() => setTab("chat")}>Ask</button>
            <PushToggle pushState={pushState} onSubscribe={subscribe} onUnsubscribe={unsubscribe} />
            <button className="push-btn" onClick={signOutUser}>Sign out</button>
          </div>
        </div>
      </header>

      {tab === "chat" ? <Chat /> : tab === "ride" ? <CyclingProgress /> : (
        <>
          <div className="date-nav">
            <button className="date-nav-btn" onClick={() => shiftDate(-1)}>‹</button>
            <span className="date-nav-label">{formatDate(viewDate)}</span>
            <button className="date-nav-btn" onClick={() => shiftDate(1)} disabled={isToday}>›</button>
          </div>

          {balance && (
            <div className="balance-section">
              {balance.status !== "historical" && (
                <BalanceBar kcalIn={balance.kcal_in} kcalBurned={balance.kcal_burned} kcalTarget={balance.kcal_target} />
              )}
              <Recommendation text={balance.recommendation} status={balance.status} />
              <ReadinessBadge readiness={balance.readiness} />
              <CalibrationNote calibration={balance.calibration} />
              {balance.garmin_available === false && balance.status !== "historical" && (
                <p style={{fontSize:"12px",color:"var(--muted)",textAlign:"center",margin:"4px 0 0"}}>
                  ⚠ Garmin disconnected — open Settings to reconnect
                </p>
              )}
            </div>
          )}

          {isToday && (
            <form className="log-form" onSubmit={handleLog}>
              <input
                ref={inputRef}
                className="log-input"
                type="text"
                value={input}
                onChange={e => setInput(e.target.value)}
                placeholder="granola and coffee… or 45min ride…"
                maxLength={4000}
                disabled={loading}
                autoComplete="off"
                autoCapitalize="none"
              />
              <button className="log-btn" type="submit" disabled={loading || !input.trim()}>
                {loading ? "…" : "Log"}
              </button>
            </form>
          )}

          {error && <div className="error-banner">{error}</div>}

          <div className="entries">
            {manualActivities.length > 0 && manualActivities.map(a => (
              <ActivityEntry key={a.id} activity={a} onDelete={handleDeleteActivity} />
            ))}
            {manualActivities.length > 0 && <div className="entries-divider" />}
            {entries.length === 0 && (
              <p className="empty">Nothing logged yet. Tell me what you have eaten.</p>
            )}
            {entries.map(entry => (
              <FoodEntry key={entry.id} entry={entry} onDelete={handleDelete} />
            ))}
          </div>
        </>
      )}

      {tab === "food" && entries.length > 0 && (
        <div className="day-total">
          <span>Total today</span>
          <span>
            {balance?.macros_today && (
              <span className="day-macros">
                {balance.macros_today.carbs_g}g C · {balance.macros_today.protein_g}g P · {balance.macros_today.fat_g}g F ·{" "}
              </span>
            )}
            {Math.round(totalKcal)} kcal
          </span>
        </div>
      )}
      {tab === "food" && <Settings />}
    </div>
  );
}