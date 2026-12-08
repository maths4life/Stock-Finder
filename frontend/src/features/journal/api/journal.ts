import { ApiError, safeErrorDetail } from "@/shared/api/client";
import { API_URL } from "@/shared/api/config";
import type { JournalEntry, JournalEntryInput } from "@/shared/api/types";
/** GET /journal-entries */
export async function fetchJournalEntries(): Promise<JournalEntry[]> {
  const response = await fetch(`${API_URL}/journal-entries`);

  if (!response.ok) {
    throw new ApiError("Failed to fetch journal entries", response.status);
  }

  return response.json();
}

/** POST /journal-entries */
export async function createJournalEntry(input: JournalEntryInput): Promise<JournalEntry> {
  const response = await fetch(`${API_URL}/journal-entries`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });

  if (!response.ok) {
    const detail = await safeErrorDetail(response);
    throw new ApiError(detail ?? "Failed to create journal entry", response.status);
  }

  return response.json();
}

/** PUT /journal-entries/{id} */
export async function updateJournalEntry(
  id: string,
  input: JournalEntryInput,
): Promise<JournalEntry> {
  const response = await fetch(`${API_URL}/journal-entries/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });

  if (!response.ok) {
    const detail = await safeErrorDetail(response);
    throw new ApiError(detail ?? "Failed to update journal entry", response.status);
  }

  return response.json();
}

/** DELETE /journal-entries/{id} */
export async function deleteJournalEntry(id: string): Promise<void> {
  const response = await fetch(`${API_URL}/journal-entries/${id}`, { method: "DELETE" });

  if (!response.ok && response.status !== 204) {
    const detail = await safeErrorDetail(response);
    throw new ApiError(detail ?? "Failed to delete journal entry", response.status);
  }
}
