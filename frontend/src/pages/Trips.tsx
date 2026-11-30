import React, { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Cake, CalendarDays, Check, ChevronDown, ChevronRight, FolderPlus, Home, Images,
  MapPin, Merge, MessageCircle, Plus, Search, Sparkles, Trash2, Users, X,
} from "lucide-react";
import {
  applyTrip,
  detectTrips,
  getTripSettings,
  listTrips,
  mergeTrip,
  saveTripSettings,
  suggestTripName,
  updateTrip,
} from "../services/api";
import type { HomeLocation, Trip, TripDetectResult, TripKind, TripSettings, TripStatus } from "../types";
import Thumbnail from "../components/Thumbnail";
import { formatApiError } from "../utils/apiError";
import { formatRange, nightsBetween } from "../utils/tripFormat";

const STATUS_TABS: { key: TripStatus | "all"; label: string }[] = [
  { key: "suggested", label: "Suggested" },
  { key: "approved", label: "Approved" },
  { key: "applied", label: "Albums created" },
  { key: "rejected", label: "Rejected" },
  { key: "all", label: "All" },
];

const KIND_LABEL: Record<TripKind, string> = {
  trip: "Trip",
  day_trip: "Day trip",
  event: "Event",
};

const KIND_COLOR: Record<TripKind, string> = {
  trip: "#38bdf8",
  day_trip: "#a78bfa",
  event: "#f59e0b",
};

const card: React.CSSProperties = {
  background: "#0f172a", border: "1px solid #1e293b", borderRadius: 12, padding: 16,
};

const btn = (bg: string, fg = "white", border = "none"): React.CSSProperties => ({
  display: "inline-flex", alignItems: "center", gap: 6,
  padding: "6px 12px", borderRadius: 8, border, background: bg, color: fg,
  fontSize: 12, fontWeight: 600, cursor: "pointer",
});

const chip: React.CSSProperties = {
  display: "inline-flex", alignItems: "center", gap: 4,
  padding: "2px 8px", borderRadius: 999, background: "#1e293b",
  color: "#cbd5e1", fontSize: 11,
};

export default function Trips() {
  const qc = useQueryClient();
  const [status, setStatus] = useState<TripStatus | "all">("suggested");
  const [kind, setKind] = useState<TripKind | "all">("all");
  const [lastDetect, setLastDetect] = useState<TripDetectResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [namingAll, setNamingAll] = useState<{ done: number; total: number } | null>(null);

  const { data: trips = [], isLoading } = useQuery({
    queryKey: ["trips", status, kind],
    queryFn: () => listTrips({
      status: status === "all" ? undefined : status,
      kind: kind === "all" ? undefined : kind,
    }),
  });

  const refresh = () => qc.invalidateQueries({ queryKey: ["trips"] });

  const detectMut = useMutation({
    mutationFn: detectTrips,
    onSuccess: (r) => { setLastDetect(r); setError(null); setStatus("suggested"); refresh(); },
    onError: (e) => setError(formatApiError(e, "Could not look for trips")),
  });

  const nameAll = async () => {
    const todo = trips.filter((t) => !t.ai_name && t.status !== "applied");
    setNamingAll({ done: 0, total: todo.length });
    setError(null);
    for (let i = 0; i < todo.length; i++) {
      try {
        await suggestTripName(todo[i].id);
      } catch (e) {
        setError(formatApiError(e, "AI naming failed"));
        break;
      }
      setNamingAll({ done: i + 1, total: todo.length });
      refresh();
    }
    setNamingAll(null);
    refresh();
  };

  return (
    <div style={{ padding: "32px 40px", maxWidth: 1200 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 18, gap: 12 }}>
        <div>
          <h1 style={{ fontSize: 24, fontWeight: 700, color: "#f1f5f9", margin: 0 }}>Trips &amp; events</h1>
          <p style={{ fontSize: 14, color: "#64748b", margin: "4px 0 0" }}>
            Photos grouped by when and where they were taken. Approve a group to turn it into an Immich album.
          </p>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button
            onClick={() => nameAll()}
            disabled={!!namingAll || trips.length === 0}
            style={{ ...btn("transparent", "#e2e8f0", "1px solid #334155"), padding: "8px 14px", fontSize: 13 }}
          >
            <Sparkles size={13} />
            {namingAll ? `Naming ${namingAll.done}/${namingAll.total}…` : "Name all with AI"}
          </button>
          <button
            onClick={() => detectMut.mutate()}
            disabled={detectMut.isPending}
            style={{ ...btn("#1e40af"), padding: "8px 16px", fontSize: 13 }}
          >
            <Search size={13} /> {detectMut.isPending ? "Looking…" : "Find trips"}
          </button>
        </div>
      </div>

      {error && (
        <div role="alert" style={{ ...card, borderColor: "#7f1d1d", color: "#fca5a5", marginBottom: 12 }}>{error}</div>
      )}
      {lastDetect && (
        <div style={{ ...card, borderColor: "#1e3a5f", color: "#7dd3fc", marginBottom: 12, fontSize: 13 }}>
          Scanned {lastDetect.scanned_assets} photos: found {lastDetect.trips} trip{lastDetect.trips === 1 ? "" : "s"}
          {lastDetect.day_trips ? `, ${lastDetect.day_trips} day trips` : ""}
          {` and ${lastDetect.events} event${lastDetect.events === 1 ? "" : "s"}`}.
          {(lastDetect.ai_names_cleared ?? 0) > 0 && ` ${lastDetect.ai_names_cleared} group${lastDetect.ai_names_cleared === 1 ? "" : "s"} changed enough that ${lastDetect.ai_names_cleared === 1 ? "its" : "their"} AI name was cleared (use Name all with AI).`}
          {lastDetect.albums_with_new_photos > 0 &&` ${lastDetect.new_photos_for_albums} new photos can be added to ${lastDetect.albums_with_new_photos} existing album${lastDetect.albums_with_new_photos === 1 ? "" : "s"} (see Albums created).`}
          {(lastDetect.routine_skipped ?? 0) > 0 && ` ${lastDetect.routine_skipped} visit${lastDetect.routine_skipped === 1 ? "" : "s"} to everyday places (work, school, errands) were skipped.`}
          {lastDetect.home_periods && lastDetect.home_periods.length > 1 && (
            <div style={{ marginTop: 6 }}>
              Home over the years: {lastDetect.home_periods.map((h) => `${h.name ?? "home"} (${h.from ? h.from.slice(0, 7) : "…"} – ${h.to ? h.to.slice(0, 7) : "now"})`).join(", ")}.
            </div>
          )}
          {lastDetect.skipped_already_decided > 0 && ` ${lastDetect.skipped_already_decided} already decided earlier were left alone.`}
          {lastDetect.scanned_assets === 0 && " Sync your library from the Dashboard first."}
        </div>
      )}

      <SettingsPanel open={showSettings} onToggle={() => setShowSettings((v) => !v)} />

      <div style={{ display: "flex", gap: 6, margin: "16px 0 12px", flexWrap: "wrap" }}>
        {STATUS_TABS.map((t) => (
          <button
            key={t.key}
            onClick={() => setStatus(t.key)}
            style={btn(status === t.key ? "#1e293b" : "transparent", status === t.key ? "#f1f5f9" : "#64748b", "1px solid #1e293b")}
          >
            {t.label}
          </button>
        ))}
        <span style={{ flex: 1 }} />
        {(["all", "trip", "day_trip", "event"] as const).map((k) => (
          <button
            key={k}
            onClick={() => setKind(k)}
            style={btn(kind === k ? "#1e293b" : "transparent", kind === k ? "#f1f5f9" : "#64748b", "1px solid #1e293b")}
          >
            {k === "all" ? "All kinds" : KIND_LABEL[k]}
          </button>
        ))}
      </div>

      {isLoading && <div style={{ color: "#64748b" }}>Loading…</div>}
      {!isLoading && trips.length === 0 && (
        <div style={{ ...card, textAlign: "center", color: "#64748b", padding: 32 }}>
          Nothing here yet. Click <b>Find trips</b> to group your synced photos.
        </div>
      )}
      <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        {trips.map((t) => (
          <TripCard key={t.id} trip={t} onChanged={refresh} onError={setError} />
        ))}
      </div>
    </div>
  );
}

function TripCard({
  trip, onChanged, onError,
}: { trip: Trip; onChanged: () => void; onError: (msg: string) => void }) {
  // null = not editing; show the server value.
  const [draft, setDraft] = useState<string | null>(null);
  const name = draft ?? trip.display_name;

  const wrap = <T,>(fn: () => Promise<T>, fallback: string) => async () => {
    try {
      await fn();
      onChanged();
    } catch (e) {
      onError(formatApiError(e, fallback));
    }
  };

  const renameMut = useMutation({
    mutationFn: (newName: string) => wrap(() => updateTrip(trip.id, { name: newName }), "Could not rename")(),
    onSettled: () => setDraft(null),
  });
  const statusMut = useMutation({
    mutationFn: (s: "approved" | "rejected" | "suggested") => wrap(() => updateTrip(trip.id, { status: s }), "Could not update")(),
  });
  const aiMut = useMutation({ mutationFn: wrap(() => suggestTripName(trip.id), "AI naming failed") });
  const applyMut = useMutation({ mutationFn: wrap(() => applyTrip(trip.id), "Could not create the album") });
  const mergeMut = useMutation({
    mutationFn: (intoId: string) => wrap(() => mergeTrip(trip.id, intoId), "Could not merge")(),
  });

  const prev = trip.merge_into;
  const canMerge = !!prev && trip.status !== "rejected" && !(trip.immich_album_id && prev.has_album);
  const askMerge = () => {
    if (!prev) return;
    const when = prev.start_at ? ` (${formatRange(prev.start_at, prev.start_at)})` : "";
    const how = trip.immich_album_id || prev.has_album
      ? "The photos are offered to the existing album, to add with one click."
      : "They become one group, and detection keeps them together from now on.";
    if (window.confirm(`Merge with the group before it: "${prev.name}"${when}?

${how}`)) mergeMut.mutate(prev.id);
  };
  const mergeButton = canMerge ? (
    <button
      onClick={askMerge}
      disabled={mergeMut.isPending}
      title={prev ? `Join with "${prev.name}"` : undefined}
      style={btn("transparent", "#e2e8f0", "1px solid #334155")}
    >
      <Merge size={12} /> {mergeMut.isPending ? "Merging…" : "Merge with previous"}
    </button>
  ) : null;

  const nights = nightsBetween(trip.start_at, trip.end_at);
  const applied = trip.status === "applied";
  const color = KIND_COLOR[trip.kind] ?? "#38bdf8";
  const places = trip.places.slice(0, 4);

  const commitName = () => {
    if (draft === null) return;
    if (draft.trim() && draft.trim() !== trip.display_name) renameMut.mutate(draft.trim());
    else setDraft(null);
  };

  return (
    <div style={{ ...card, borderLeft: `3px solid ${color}` }}>
      <div style={{ display: "flex", alignItems: "flex-start", gap: 12 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
            <span style={{ ...chip, background: "transparent", border: `1px solid ${color}`, color }}>
              {KIND_LABEL[trip.kind] ?? trip.kind}
            </span>
            {trip.ai_is_trip === "no" && trip.kind !== "event" && (
              <span style={{ ...chip, color: "#fbbf24" }} title="The AI thinks this may be routine, not a trip">
                AI: maybe not a trip
              </span>
            )}
            {trip.status !== "suggested" && <span style={{ ...chip }}>{trip.status}</span>}
            {trip.merged && <span style={{ ...chip }} title="Merged by you; detection keeps it together">merged</span>}
          </div>
          <input
            aria-label="Album name"
            value={name}
            disabled={applied}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={commitName}
            onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); }}
            style={{
              width: "100%", background: "transparent", border: "1px solid transparent",
              borderRadius: 6, padding: "2px 4px", marginLeft: -4,
              color: "#f1f5f9", fontSize: 17, fontWeight: 700,
            }}
          />
          {trip.ai_description && (
            <div style={{ color: "#94a3b8", fontSize: 13, marginTop: 2 }}>{trip.ai_description}</div>
          )}
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 8 }}>
            <span style={chip}>
              <CalendarDays size={11} /> {formatRange(trip.start_at, trip.end_at)}
              {trip.kind === "trip" && nights > 0 ? ` · ${nights} night${nights === 1 ? "" : "s"}` : ""}
            </span>
            <span style={chip}><Images size={11} /> {trip.asset_count} photos</span>
            {places.map((p) => (
              <span key={`${p.city}-${p.country}`} style={chip}>
                <MapPin size={11} /> {[p.city, p.country].filter(Boolean).join(", ")}
              </span>
            ))}
            {trip.max_distance_km != null && (
              <span style={chip}><Home size={11} /> {Math.round(trip.max_distance_km)} km away</span>
            )}
            {trip.legs && trip.legs.length > 1 && (
              <span style={chip} title="Stops on this trip (nights)">
                Route: {trip.legs.map((l) => `${l.place ?? "?"} (${l.nights})`).join(" → ")}
              </span>
            )}
            {trip.people.length > 0 && (
              <span style={chip} title={trip.people.map((p) => p.name).join(", ")}>
                <Users size={11} /> {trip.people.slice(0, 3).map((p) => p.name).join(", ")}
                {trip.people.length > 3 ? ` +${trip.people.length - 3}` : ""}
              </span>
            )}
            {trip.birthdays.map((b) => (
              <span key={b.person_id} style={{ ...chip, color: "#f9a8d4" }}>
                <Cake size={11} /> {b.name} turns {b.age}
              </span>
            ))}
          </div>
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: 6, alignItems: "stretch" }}>
          {applied ? (
            <>
              <span style={{ ...chip, color: "#86efac", padding: "6px 10px" }}><Check size={12} /> Album created</span>
              {trip.pending_asset_count > 0 && (
                <button onClick={() => applyMut.mutate()} disabled={applyMut.isPending} style={btn("#16a34a")}>
                  <Plus size={12} /> {applyMut.isPending ? "Adding…" : `Add ${trip.pending_asset_count} new photo${trip.pending_asset_count === 1 ? "" : "s"}`}
                </button>
              )}
              {mergeButton}
            </>
          ) : trip.status === "applying" ? (
            <>
              <span style={{ ...chip, padding: "6px 10px" }}>Creating album…</span>
              <button
                onClick={() => applyMut.mutate()}
                disabled={applyMut.isPending}
                title="If this has been stuck for a while, try again. An album that was already made is reused, not duplicated."
                style={btn("transparent", "#e2e8f0", "1px solid #334155")}
              >
                {applyMut.isPending ? "Retrying…" : "Retry"}
              </button>
            </>
          ) : (
            <>
              <button onClick={() => applyMut.mutate()} disabled={applyMut.isPending || trip.status === "rejected"} style={btn("#16a34a")}>
                <FolderPlus size={12} /> {applyMut.isPending ? "Creating…" : "Create album"}
              </button>
              <button onClick={() => aiMut.mutate()} disabled={aiMut.isPending} style={btn("transparent", "#e2e8f0", "1px solid #334155")}>
                <Sparkles size={12} /> {aiMut.isPending ? "Thinking…" : trip.ai_name ? "New AI name" : "AI name"}
              </button>
              {mergeButton}
              {trip.status === "rejected" ? (
                <button onClick={() => statusMut.mutate("suggested")} style={btn("transparent", "#94a3b8", "1px solid #334155")}>
                  Undo reject
                </button>
              ) : (
                <button onClick={() => statusMut.mutate("rejected")} style={btn("transparent", "#ef4444", "1px solid #334155")}>
                  <X size={12} /> Reject
                </button>
              )}
            </>
          )}
        </div>
      </div>
      {trip.error_message && (
        <div style={{ color: "#fca5a5", fontSize: 12, marginTop: 8 }}>{trip.error_message}</div>
      )}
      {trip.sample_asset_ids.length > 0 && (
        <div style={{ display: "flex", gap: 6, marginTop: 12, overflowX: "auto" }}>
          {trip.sample_asset_ids.map((id) => <Thumbnail key={id} assetId={id} size={84} />)}
        </div>
      )}
      {trip.face_matched_count > 0 && (
        <div style={{ marginTop: 8 }}>
          <span style={{ ...chip, color: "#86efac" }} title="Photos received in chat apps during the trip that show only people who are also in your own photos from it.">
            <MessageCircle size={11} /> {trip.face_matched_count} chat photo{trip.face_matched_count === 1 ? "" : "s"} added: same people
          </span>
        </div>
      )}
      {trip.shared_asset_count > 0 && (
        <SharedPhotos trip={trip} onChanged={onChanged} onError={onError} />
      )}
    </div>
  );
}

/** Photos received in chat apps during the trip: shown apart, opt-in only. */
function SharedPhotos({
  trip, onChanged, onError,
}: { trip: Trip; onChanged: () => void; onError: (msg: string) => void }) {
  const [open, setOpen] = useState(false);
  const toggleMut = useMutation({
    mutationFn: (include: boolean) => updateTrip(trip.id, { include_shared: include }),
    onSuccess: () => onChanged(),
    onError: (e) => onError(formatApiError(e, "Could not update")),
  });
  const more = trip.shared_asset_count - trip.shared_sample_ids.length;
  const n = trip.shared_asset_count;

  return (
    <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px dashed #1e293b" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <span style={{ ...chip, color: "#a5b4fc" }} title="Received in WhatsApp, Snapchat, Messenger or Signal during the trip. They show someone who is not in your own trip photos, or no faces at all, and their time is when they arrived, not when they were taken.">
          <MessageCircle size={11} /> {n} shared photo{n === 1 ? "" : "s"} from chat apps
        </span>
        <button
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          style={{ ...btn("transparent", "#94a3b8"), padding: "2px 6px", fontSize: 11 }}
        >
          {open ? "Hide" : "Show"}
        </button>
        <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, color: "#cbd5e1", cursor: "pointer" }}>
          <input
            type="checkbox"
            checked={trip.include_shared}
            disabled={toggleMut.isPending}
            onChange={(e) => toggleMut.mutate(e.target.checked)}
          />
          Include in album
        </label>
        {!trip.include_shared && (
          <span style={{ fontSize: 11, color: "#64748b" }}>Left out: other people or no faces, so they may be from somewhere else.</span>
        )}
      </div>
      {open && (
        <div style={{ display: "flex", gap: 6, marginTop: 8, overflowX: "auto", alignItems: "center" }}>
          {trip.shared_sample_ids.map((id) => <Thumbnail key={id} assetId={id} size={64} />)}
          {more > 0 && <span style={{ fontSize: 11, color: "#64748b", whiteSpace: "nowrap" }}>+{more} more</span>}
        </div>
      )}
    </div>
  );
}

function NumberField({
  label, value, onChange, step = 1, hint,
}: { label: string; value: number; onChange: (v: number) => void; step?: number; hint?: string }) {
  return (
    <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12, color: "#94a3b8" }}>
      {label}
      <input
        type="number"
        value={value}
        step={step}
        onChange={(e) => onChange(Number(e.target.value))}
        style={{ background: "#1e293b", border: "1px solid #334155", borderRadius: 6, padding: "6px 8px", color: "#f1f5f9" }}
      />
      {hint && <span style={{ fontSize: 11, color: "#64748b" }}>{hint}</span>}
    </label>
  );
}

function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, color: "#cbd5e1" }}>
      <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      {label}
    </label>
  );
}

function SettingsPanel({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["trip-settings"], queryFn: getTripSettings });
  // Local edits on top of the loaded settings; null = unchanged.
  const [draftForm, setDraftForm] = useState<TripSettings | null>(null);
  const [saved, setSaved] = useState(false);
  const form = draftForm ?? data ?? null;
  const setForm = (fn: (f: TripSettings) => TripSettings) =>
    setDraftForm((prev) => {
      const base = prev ?? data;
      return base ? fn(base) : prev;
    });

  const saveMut = useMutation({
    mutationFn: (s: TripSettings) => saveTripSettings(s),
    onSuccess: (s) => {
      qc.setQueryData(["trip-settings"], s);
      setDraftForm(null);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    },
  });

  const set = <K extends keyof TripSettings>(key: K, value: TripSettings[K]) =>
    setForm((f) => ({ ...f, [key]: value }));

  const setHome = (i: number, patch: Partial<HomeLocation>) =>
    setForm((f) => ({
      ...f,
      home_locations: f.home_locations.map((h, j) => (j === i ? { ...h, ...patch } : h)),
    }));

  return (
    <div style={card}>
      <button
        onClick={onToggle}
        style={{ ...btn("transparent", "#cbd5e1"), padding: 0, fontSize: 13 }}
        aria-expanded={open}
      >
        {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />} Detection settings
      </button>
      {open && form && (
        <div style={{ marginTop: 14, display: "flex", flexDirection: "column", gap: 16 }}>
          <div>
            <div style={{ fontSize: 13, color: "#e2e8f0", fontWeight: 600, marginBottom: 6 }}>Home places</div>
            <div style={{ fontSize: 12, color: "#64748b", marginBottom: 8 }}>
              <b>Home</b>: where you live (add dates if you moved). <b>Cabin</b>: visits are still trips, named after
              the place. <b>Everyday place</b>: work, school or family next door, never a trip on its own.
              With auto-detect on, home is also worked out year by year from where you take photos most days.
            </div>
            {form.home_locations.map((h, i) => (
              <div key={i} style={{ display: "grid", gridTemplateColumns: "1.1fr 0.9fr 0.9fr 0.9fr 0.7fr 1fr 1fr auto", gap: 8, marginBottom: 6 }}>
                <input aria-label="Place name" value={h.name} onChange={(e) => setHome(i, { name: e.target.value })} style={inputStyle} />
                <select aria-label="Place type" value={h.kind ?? "home"} onChange={(e) => setHome(i, { kind: e.target.value as HomeLocation["kind"] })} style={inputStyle}>
                  <option value="home">Home</option>
                  <option value="cabin">Cabin</option>
                  <option value="routine">Everyday place</option>
                </select>
                <input aria-label="Latitude" type="number" step="0.0001" value={h.latitude} onChange={(e) => setHome(i, { latitude: Number(e.target.value) })} style={inputStyle} />
                <input aria-label="Longitude" type="number" step="0.0001" value={h.longitude} onChange={(e) => setHome(i, { longitude: Number(e.target.value) })} style={inputStyle} />
                <input aria-label="Radius km" type="number" placeholder="size km" title="How big the place is. Home: trips still start at the away distance." value={h.radius_km ?? ""} onChange={(e) => setHome(i, { radius_km: e.target.value === "" ? null : Number(e.target.value) })} style={inputStyle} />
                <input aria-label="From date" type="date" title="Lived/used here from (optional)" value={h.valid_from ?? ""} onChange={(e) => setHome(i, { valid_from: e.target.value || null })} style={inputStyle} />
                <input aria-label="To date" type="date" title="Lived/used here until (optional)" value={h.valid_to ?? ""} onChange={(e) => setHome(i, { valid_to: e.target.value || null })} style={inputStyle} />
                <button
                  aria-label="Remove place"
                  onClick={() => set("home_locations", form.home_locations.filter((_, j) => j !== i))}
                  style={btn("transparent", "#ef4444", "1px solid #334155")}
                >
                  <Trash2 size={12} />
                </button>
              </div>
            ))}
            <button
              onClick={() => set("home_locations", [...form.home_locations, { name: form.home_locations.length ? "Cabin" : "Home", latitude: 0, longitude: 0, radius_km: null, kind: form.home_locations.length ? "cabin" : "home", valid_from: null, valid_to: null }])}
              style={btn("transparent", "#7dd3fc", "1px solid #334155")}
            >
              <Plus size={12} /> Add place
            </button>
            <div style={{ fontSize: 11, color: "#64748b", marginTop: 6 }}>
              Tip: right-click a spot in Google Maps to copy its latitude and longitude.
            </div>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 12 }}>
            <NumberField label="Away from home after (km)" value={form.away_distance_km} onChange={(v) => set("away_distance_km", v)} />
            <NumberField label="Allowed gap inside a trip (days)" value={form.max_gap_days} step={0.5} onChange={(v) => set("max_gap_days", v)} hint="Days without photos that don't end a trip" />
            <NumberField label="Min photos per trip" value={form.min_assets} onChange={(v) => set("min_assets", v)} />
            <NumberField label="Min nights" value={form.min_nights} onChange={(v) => set("min_nights", v)} />
            <NumberField label="Event: new event after a gap of (hours)" value={form.event_gap_hours} step={0.5} onChange={(v) => set("event_gap_hours", v)} />
            <NumberField label="Event: min moments" hint="A burst of photos counts once" value={form.event_min_assets} onChange={(v) => set("event_min_assets", v)} />
            <NumberField label="Birthday window (± days)" value={form.birthday_window_days} onChange={(v) => set("birthday_window_days", v)} hint="Parties are often on a nearby weekend" />
            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12, color: "#94a3b8" }}>
              AI name language
              <input value={form.name_language} onChange={(e) => set("name_language", e.target.value)} style={inputStyle} />
            </label>
          </div>

          <div style={{ display: "flex", gap: 20, flexWrap: "wrap" }}>
            <Toggle label="Auto-detect home over the years" checked={form.auto_home} onChange={(v) => set("auto_home", v)} />
            <Toggle label="Skip everyday places (work, school)" checked={form.detect_routine_places} onChange={(v) => set("detect_routine_places", v)} />
            <Toggle label="Find events at home (birthdays, Christmas…)" checked={form.detect_home_events} onChange={(v) => set("detect_home_events", v)} />
            <Toggle label="Include day trips" checked={form.include_day_trips} onChange={(v) => set("include_day_trips", v)} />
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <button onClick={() => saveMut.mutate(form)} disabled={saveMut.isPending} style={btn("#1e40af")}>
              Save settings
            </button>
            {saved && <span style={{ color: "#86efac", fontSize: 12 }}>Saved. Click “Find trips” to regroup.</span>}
            {saveMut.isError && <span style={{ color: "#fca5a5", fontSize: 12 }}>{formatApiError(saveMut.error, "Could not save")}</span>}
          </div>
        </div>
      )}
    </div>
  );
}

const inputStyle: React.CSSProperties = {
  background: "#1e293b", border: "1px solid #334155", borderRadius: 6,
  padding: "6px 8px", color: "#f1f5f9", fontSize: 13,
};
