import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";

const mocks = vi.hoisted(() => ({
  listPeople: vi.fn(),
  setPersonBirthDate: vi.fn(),
}));

vi.mock("../services/api", () => ({
  ...mocks,
  getPersonThumbnailUrl: (id: string) => `/api/people/${id}/thumbnail`,
}));

import People from "../pages/People";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}><People /></QueryClientProvider>
  );
}

beforeEach(() => {
  mocks.listPeople.mockReset();
  mocks.setPersonBirthDate.mockReset();
  mocks.listPeople.mockResolvedValue([
    { id: "p1", name: "Emma", birth_date: "2018-03-15", age: 7, is_hidden: false, is_favorite: true },
    { id: "p2", name: "Ola", birth_date: null, age: null, is_hidden: false, is_favorite: false },
  ]);
});

describe("People page", () => {
  it("lists people with ages", async () => {
    renderPage();
    expect(await screen.findByText("Emma")).toBeInTheDocument();
    expect(screen.getByText("7 years old")).toBeInTheDocument();
    expect(screen.getByText("1 of 2 have a birthday")).toBeInTheDocument();
  });

  it("filters to people without a birthday", async () => {
    renderPage();
    await screen.findByText("Emma");
    fireEvent.click(screen.getByLabelText("Only people without a birthday"));
    expect(screen.queryByText("Emma")).not.toBeInTheDocument();
    expect(screen.getByText("Ola")).toBeInTheDocument();
  });

  it("saves a birthday on blur", async () => {
    mocks.setPersonBirthDate.mockResolvedValue({
      id: "p2", name: "Ola", birth_date: "2016-09-01", age: 9, is_hidden: false, is_favorite: false,
    });
    renderPage();
    const input = await screen.findByLabelText("Birthday for Ola");
    fireEvent.change(input, { target: { value: "2016-09-01" } });
    fireEvent.blur(input);
    await waitFor(() => expect(mocks.setPersonBirthDate).toHaveBeenCalledWith("p2", "2016-09-01"));
    expect(await screen.findByText("9 years old")).toBeInTheDocument();
  });

  it("does not save when nothing changed", async () => {
    renderPage();
    const input = await screen.findByLabelText("Birthday for Emma");
    fireEvent.blur(input);
    expect(mocks.setPersonBirthDate).not.toHaveBeenCalled();
  });

  it("shows Immich errors", async () => {
    mocks.listPeople.mockRejectedValue({ response: { data: { detail: "Immich down" } } });
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich down");
  });
});
