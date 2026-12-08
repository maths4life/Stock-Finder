export const API_URL =
  import.meta.env.VITE_API_URL ||
  (typeof process !== "undefined" ? process.env?.VITE_API_URL : undefined) ||
  "http://127.0.0.1:8000";
