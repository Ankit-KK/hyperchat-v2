"use client";

import { createApiClient, DEV_API_BASE_URL } from "@hyperchat/api-client";

/** Inlined at build time; every non-production build uses the DEV API (frontend/README.md). */
export const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL || DEV_API_BASE_URL;

/** One client per tab: the CSRF token from GET /auth/session stays in its memory (never browser storage). */
export const adminApi = createApiClient({ baseUrl: API_BASE_URL, init: { cache: "no-store" } });
export type AdminApi = typeof adminApi;
