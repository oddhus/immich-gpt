import React, { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Cake, Check, Search, User } from "lucide-react";
import { getPersonThumbnailUrl, listPeople, setPersonBirthDate } from "../services/api";
import type { Person } from "../types";
import { formatApiError } from "../utils/apiError";

const card: React.CSSProperties = {
  background: "#0f172a", border: "1px solid #1e293b", borderRadius: 12, padding: 14,
};

export default function People() {
  const { data: people = [], isLoading, isError, error } = useQuery({
    queryKey: ["people"],
    queryFn: listPeople,
  });
  const [query, setQuery] = useState("");
  const [missingOnly, setMissingOnly] = useState(false);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return people.filter((p) =>
      (!q || p.name.toLowerCase().includes(q)) && (!missingOnly || !p.birth_date)
    );
  }, [people, query, missingOnly]);

  const withBirthday = people.filter((p) => p.birth_date).length;

  return (
    <div style={{ padding: "32px 40px", maxWidth: 1200 }}>
      <div style={{ marginBottom: 18 }}>
        <h1 style={{ fontSize: 24, fontWeight: 700, color: "#f1f5f9", margin: 0 }}>People &amp; birthdays</h1>
        <p style={{ fontSize: 14, color: "#64748b", margin: "4px 0 0" }}>
          Birth dates are saved in Immich, so Immich shows ages too. Trip detection uses them to name birthday events.
        </p>
      </div>

      <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 16 }}>
        <div style={{ position: "relative", flex: "0 1 320px" }}>
          <Search size={14} color="#64748b" style={{ position: "absolute", left: 10, top: 9 }} />
          <input
            aria-label="Search people"
            placeholder="Search names"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{
              width: "100%", background: "#1e293b", border: "1px solid #334155", borderRadius: 8,
              padding: "7px 10px 7px 30px", color: "#f1f5f9", fontSize: 13,
            }}
          />
        </div>
        <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13, color: "#cbd5e1" }}>
          <input type="checkbox" checked={missingOnly} onChange={(e) => setMissingOnly(e.target.checked)} />
          Only people without a birthday
        </label>
        <span style={{ marginLeft: "auto", fontSize: 12, color: "#64748b" }}>
          {withBirthday} of {people.length} have a birthday
        </span>
      </div>

      {isLoading && <div style={{ color: "#64748b" }}>Loading people from Immich…</div>}
      {isError && (
        <div role="alert" style={{ ...card, borderColor: "#7f1d1d", color: "#fca5a5" }}>
          {formatApiError(error, "Could not load people from Immich")}
        </div>
      )}
      {!isLoading && !isError && people.length === 0 && (
        <div style={{ ...card, color: "#64748b", textAlign: "center", padding: 32 }}>
          No named people yet. Name faces in Immich (Explore → People) and they will show up here.
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))", gap: 12 }}>
        {shown.map((p) => <PersonCard key={p.id} person={p} />)}
      </div>
    </div>
  );
}

function PersonCard({ person }: { person: Person }) {
  const qc = useQueryClient();
  // null = not editing; show the stored value.
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? person.birth_date ?? "";
  const [imgError, setImgError] = useState(false);
  const [saved, setSaved] = useState(false);

  const mut = useMutation({
    mutationFn: (bd: string | null) => setPersonBirthDate(person.id, bd),
    onSuccess: (updated) => {
      qc.setQueryData<Person[]>(["people"], (old) =>
        old?.map((p) => (p.id === person.id ? { ...p, birth_date: updated.birth_date, age: updated.age } : p))
      );
      setSaved(true);
      setTimeout(() => setSaved(false), 1500);
    },
    onSettled: () => setDraft(null),
  });

  const save = () => {
    if (draft === null) return;
    const next = draft || null;
    if (next !== (person.birth_date ?? null)) mut.mutate(next);
    else setDraft(null);
  };

  const today = new Date().toISOString().slice(0, 10);

  return (
    <div style={{ ...card, display: "flex", gap: 12, alignItems: "center" }}>
      <div style={{
        width: 56, height: 56, borderRadius: "50%", overflow: "hidden", flexShrink: 0,
        background: "#1e293b", display: "flex", alignItems: "center", justifyContent: "center",
      }}>
        {imgError ? (
          <User size={22} color="#475569" />
        ) : (
          <img
            src={getPersonThumbnailUrl(person.id)}
            alt=""
            onError={() => setImgError(true)}
            style={{ width: "100%", height: "100%", objectFit: "cover" }}
          />
        )}
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ color: "#f1f5f9", fontWeight: 600, fontSize: 14, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {person.name}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 6 }}>
          <Cake size={13} color={person.birth_date ? "#f9a8d4" : "#475569"} />
          <input
            type="date"
            aria-label={`Birthday for ${person.name}`}
            value={value}
            max={today}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={save}
            style={{
              background: "#1e293b", border: "1px solid #334155", borderRadius: 6,
              padding: "3px 6px", color: "#f1f5f9", fontSize: 12, colorScheme: "dark",
            }}
          />
          {saved && <Check size={13} color="#86efac" aria-label="Saved" />}
        </div>
        <div style={{ fontSize: 11, color: "#64748b", marginTop: 4, minHeight: 14 }}>
          {mut.isError
            ? <span style={{ color: "#fca5a5" }}>{formatApiError(mut.error, "Could not save")}</span>
            : person.age != null ? `${person.age} years old` : ""}
        </div>
      </div>
    </div>
  );
}
