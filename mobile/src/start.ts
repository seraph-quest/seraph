import { router } from "expo-router";
import { newID } from "./settings";
import type { CheckinKind } from "./types";

export interface ThreadStart {
  text: string;
  checkin?: CheckinKind;
}

const seeds = new Map<string, ThreadStart>();

export function openCoachThread(seed?: ThreadStart, existingID?: string) {
  const id = existingID ?? newID();
  if (seed) {
    seeds.clear();
    seeds.set(id, seed);
  }
  router.push({ pathname: "/c/[id]", params: { id, ...(existingID ? {} : { fresh: "yes" }) } });
}

export function takeThreadStart(id: string) {
  const seed = seeds.get(id);
  seeds.delete(id);
  return seed;
}
