import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import type { Trip } from "../types";

const mocks = vi.hoisted(() => ({
  listTrips: vi.fn(),
  detectTrips: vi.fn(),
  getTripSettings: vi.fn(),
  saveTripSettings: vi.fn(),
  updateTrip: vi.fn(),
  suggestTripName: vi.fn(),
  applyTrip: vi.fn(),
  mergeTrip: vi.fn(),
}));

vi.mock("../services/api", () => ({
  ...mocks,
  getThumbnailUrl: (id: string) => `/api/thumbnails/${id}`,
}));

import Trips from "../pages/Trips";

const trip: Trip = {
  id: "t1",
  kind: "trip",
  status: "suggested",
  start_at: "2025-06-10T10:00:00",
  end_at: "2025-06-14T15:00:00",
  asset_count: 42,
  pending_asset_count: 0,
  shared_asset_count: 0,
  face_matched_count: 0,
  shared_sample_ids: [],
  include_shared: false,
  sample_asset_ids: ["a1", "a2"],
  places: [{ city: "Rome", country: "Italy", count: 40 }],
  people: [{ id: "p1", name: "Emma", count: 12 }],
  birthdays: [{ person_id: "p1", name: "Emma", age: 7, date: "2025-06-12" }],
  max_distance_km: 2003.4,
  suggested_name: "Rome · June 2025",
  ai_name: null,
  ai_description: null,
  ai_is_trip: null,
  name: null,
  display_name: "Rome · June 2025",
  immich_album_id: null,
  error_message: null,
};

const settings = {
  home_locations: [], auto_home: true, away_distance_km: 50, max_gap_days: 2,
  min_assets: 15, min_nights: 1, include_day_trips: false, day_trip_min_assets: 25,
  detect_home_events: true, event_gap_hours: 3, event_min_assets: 25,
  birthday_window_days: 3, name_language: "English", detect_routine_places: true,
};

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter><Trips /></MemoryRouter>
    </QueryClientProvider>
  );
}

beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  mocks.listTrips.mockResolvedValue([trip]);
  mocks.getTripSettings.mockResolvedValue(settings);
});

describe("Trips page", () => {
  it("shows a detected trip with its details", async () => {
    renderPage();
    expect(await screen.findByDisplayValue("Rome · June 2025")).toBeInTheDocument();
    expect(screen.getByText(/42 photos/)).toBeInTheDocument();
    expect(screen.getByText(/4 nights/)).toBeInTheDocument();
    expect(screen.getByText(/Emma turns 7/)).toBeInTheDocument();
    expect(screen.getByText(/2003 km away/)).toBeInTheDocument();
  });

  it("runs detection and reports the result", async () => {
    mocks.detectTrips.mockResolvedValue({
      scanned_assets: 500, suggested: 3, kept_suggestions: 0, skipped_already_decided: 0,
      albums_with_new_photos: 1, new_photos_for_albums: 12, trips: 2, day_trips: 0, events: 1,
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Find trips/ }));
    expect(await screen.findByText(/Scanned 500 photos: found 2 trips/)).toBeInTheDocument();
    expect(screen.getByText(/12 new photos can be added to 1 existing album/)).toBeInTheDocument();
  });

  it("offers late photos for an album that already exists", async () => {
    mocks.listTrips.mockResolvedValue([{ ...trip, status: "applied", immich_album_id: "al1", pending_asset_count: 12 }]);
    mocks.applyTrip.mockResolvedValue({ ...trip, status: "applied", pending_asset_count: 0 });
    renderPage();
    expect(await screen.findByText(/Album created/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Add 12 new photos/ }));
    await waitFor(() => expect(mocks.applyTrip).toHaveBeenCalledWith("t1"));
  });

  it("merges a group with the one before it after asking", async () => {
    const prev = { id: "t0", name: "Rome, day 1", start_at: "2025-06-09T10:00:00", has_album: false };
    mocks.listTrips.mockResolvedValue([{ ...trip, merge_into: prev }]);
    mocks.mergeTrip.mockResolvedValue({ ...trip, id: "t0", merged: true });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Merge with previous/ }));
    expect(confirm.mock.calls[0][0]).toMatch(/Rome, day 1/);
    await waitFor(() => expect(mocks.mergeTrip).toHaveBeenCalledWith("t1", "t0"));
    confirm.mockRestore();
  });

  it("does not offer merging two albums", async () => {
    const prev = { id: "t0", name: "Rome, day 1", start_at: "2025-06-09T10:00:00", has_album: true };
    mocks.listTrips.mockResolvedValue([{ ...trip, status: "applied", immich_album_id: "al1", merge_into: prev }]);
    renderPage();
    expect(await screen.findByText(/Album created/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Merge with previous/ })).toBeNull();
  });

  it("creates an album for a trip", async () => {
    mocks.applyTrip.mockResolvedValue({ ...trip, status: "applied" });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Create album/ }));
    await waitFor(() => expect(mocks.applyTrip).toHaveBeenCalledWith("t1"));
  });

  it("renames a trip on blur", async () => {
    mocks.updateTrip.mockResolvedValue({ ...trip, name: "Roma!", display_name: "Roma!" });
    renderPage();
    const input = await screen.findByLabelText("Album name");
    fireEvent.change(input, { target: { value: "Roma!" } });
    fireEvent.blur(input);
    await waitFor(() => expect(mocks.updateTrip).toHaveBeenCalledWith("t1", { name: "Roma!" }));
  });

  it("asks the AI for a name", async () => {
    mocks.suggestTripName.mockResolvedValue({ ...trip, ai_name: "Roman holiday" });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /AI name/ }));
    await waitFor(() => expect(mocks.suggestTripName).toHaveBeenCalledWith("t1"));
  });

  it("shows an error when AI naming fails", async () => {
    mocks.suggestTripName.mockRejectedValue({ response: { data: { detail: "No AI provider configured." } } });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /AI name/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("No AI provider configured.");
  });

  it("saves detection settings", async () => {
    mocks.saveTripSettings.mockImplementation(async (s) => s);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Detection settings/ }));
    fireEvent.click(await screen.findByRole("button", { name: /Add place/ }));
    fireEvent.change(screen.getByLabelText("Latitude"), { target: { value: "61.1" } });
    fireEvent.click(screen.getByRole("button", { name: /Save settings/ }));
    await waitFor(() => expect(mocks.saveTripSettings).toHaveBeenCalled());
    const saved = mocks.saveTripSettings.mock.calls[0][0];
    expect(saved.home_locations).toEqual([{ name: "Home", latitude: 61.1, longitude: 0, radius_km: null, kind: "home", valid_from: null, valid_to: null }]);
  });
});

describe("Trips page: stuck album creation", () => {
  it("offers a retry when an album has been creating for a while", async () => {
    mocks.listTrips.mockResolvedValue([{ ...trip, status: "applying" }]);
    mocks.applyTrip.mockRejectedValue({ response: { data: { detail: "This album is already being created" } } });
    renderPage();
    expect(await screen.findByText("Creating album…")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(mocks.applyTrip).toHaveBeenCalledWith("t1"));
    expect(await screen.findByRole("alert")).toHaveTextContent("already being created");
  });
});

describe("Trips page: shared chat-app photos", () => {
  it("lists shared photos apart and lets the user include them", async () => {
    mocks.listTrips.mockResolvedValue([{ ...trip, shared_asset_count: 25, shared_sample_ids: ["w1", "w2"] }]);
    mocks.updateTrip.mockResolvedValue({ ...trip, include_shared: true });
    renderPage();
    expect(await screen.findByText(/25 shared photos from chat apps/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(screen.getByText("+23 more")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Include in album"));
    await waitFor(() => expect(mocks.updateTrip).toHaveBeenCalledWith("t1", { include_shared: true }));
  });
});

describe("Trips page: routes and homes", () => {
  it("shows the route of a multi-stop trip", async () => {
    mocks.listTrips.mockResolvedValue([{ ...trip, legs: [
      { place: "Madrid", country: "Spain", start: "2025-05-01T10:00:00", end: "2025-05-04T10:00:00", nights: 3 },
      { place: "Lisbon", country: "Portugal", start: "2025-05-04T20:00:00", end: "2025-05-08T10:00:00", nights: 4 },
    ] }]);
    renderPage();
    expect(await screen.findByText("Route: Madrid (3) → Lisbon (4)")).toBeInTheDocument();
  });

  it("reports where home was over the years", async () => {
    mocks.detectTrips.mockResolvedValue({
      scanned_assets: 10, suggested: 0, kept_suggestions: 0, skipped_already_decided: 0,
      albums_with_new_photos: 0, new_photos_for_albums: 0, trips: 0, day_trips: 0, events: 0,
      routine_skipped: 4,
      home_periods: [
        { from: null, to: "2022-06-30", latitude: 60.39, longitude: 5.32, auto: true, name: "Bergen" },
        { from: "2022-07-01", to: null, latitude: 60.31, longitude: 5.35, auto: true, name: "Nesttun" },
      ],
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Find trips/ }));
    expect(await screen.findByText(/Home over the years: Bergen \(… – 2022-06\), Nesttun \(2022-07 – now\)/)).toBeInTheDocument();
    expect(screen.getByText(/4 visits to everyday places/)).toBeInTheDocument();
  });

  it("lets a place be marked as a cabin with dates", async () => {
    mocks.getTripSettings.mockResolvedValue({ ...settings, home_locations: [{ name: "Hytta", latitude: 61, longitude: 10, radius_km: null, kind: "home" }] });
    mocks.saveTripSettings.mockImplementation(async (s) => s);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Detection settings/ }));
    fireEvent.change(await screen.findByLabelText("Place type"), { target: { value: "cabin" } });
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: "2020-01-01" } });
    fireEvent.click(screen.getByRole("button", { name: /Save settings/ }));
    await waitFor(() => expect(mocks.saveTripSettings).toHaveBeenCalled());
    expect(mocks.saveTripSettings.mock.calls[0][0].home_locations[0]).toMatchObject({ kind: "cabin", valid_from: "2020-01-01" });
  });
});
