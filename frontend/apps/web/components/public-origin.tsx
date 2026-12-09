"use client";

import { createContext, useContext, type ReactNode } from "react";

/**
 * The website's address as the server worked it out for this host (lib/hosts.ts publicOriginFor), for client pages
 * that link to the website's own pages (policies). null when the host is not mapped: callers then show no link.
 */
const PublicOrigin = createContext<string | null>(null);

export function PublicOriginProvider({ value, children }: { value: string | null; children: ReactNode }) {
  return <PublicOrigin.Provider value={value}>{children}</PublicOrigin.Provider>;
}

export const usePublicOrigin = () => useContext(PublicOrigin);
