"use client";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";

export type DeskState = {
  desk: { network: string; mode: string; killed: boolean; trading_unlocked: boolean; is_mainnet: boolean; killed_by?: string; limits: Record<string, any> };
  model_profile: { name: string; tier: string; default_model: string };
  feeds: { feed: string; age_s: number | null; stale: boolean; last_error: string | null; last_msg_at: string | null }[];
  symbols: string[];
  user: string;
  pending_approvals: number;
};

// Polls desk state every 5s. `connected=false` when the API can't be reached (disconnected state in the UI).
export function useDeskState(intervalMs = 5000) {
  const [state, setState] = useState<DeskState | null>(null);
  const [connected, setConnected] = useState(true);
  const refresh = useCallback(async () => {
    try {
      setState(await api<DeskState>("/state"));
      setConnected(true);
    } catch {
      setConnected(false);
    }
  }, []);
  useEffect(() => {
    refresh();
    const t = setInterval(refresh, intervalMs);
    return () => clearInterval(t);
  }, [refresh, intervalMs]);
  return { state, connected, refresh };
}
