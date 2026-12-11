import AsyncStorage from "@react-native-async-storage/async-storage";
import { requireNativeModule } from "expo";
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { parsePairing, type Pairing } from "./connection";
import { DEFAULT_SETTINGS, type Settings } from "./settingsModel";

interface PairingVault {
  load(): string | null;
  save(value: string): void;
  remove(): void;
  newID(): string;
}

const vault = () => requireNativeModule<PairingVault>("SeraphCredentials");
export const newID = () => vault().newID();

interface SettingsContextValue {
  settings: Settings;
  pairing: Pairing | null;
  loaded: boolean;
  update(values: Partial<Settings>): void;
  link(code: string): void;
  unlink(): void;
}

const SettingsContext = createContext<SettingsContextValue | null>(null);
const SETTINGS_KEY = "seraph-coach:reminders";

export function SettingsProvider({ children }: { children: ReactNode }) {
  const [settings, setSettings] = useState(DEFAULT_SETTINGS);
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    try {
      const saved = vault().load();
      if (saved) setPairing(parsePairing(saved));
    } catch {
      setPairing(null);
    }
    void AsyncStorage.getItem(SETTINGS_KEY).then((value) => {
      if (value) setSettings({ ...DEFAULT_SETTINGS, ...JSON.parse(value) });
    }).catch(() => {}).finally(() => setLoaded(true));
  }, []);

  useEffect(() => {
    if (loaded) void AsyncStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)).catch(() => {});
  }, [loaded, settings]);

  const update = useCallback((values: Partial<Settings>) => {
    setSettings((current) => ({ ...current, ...values }));
  }, []);

  function link(code: string) {
    const next = parsePairing(code);
    vault().save(JSON.stringify(next));
    setPairing(next);
  }

  function unlink() {
    vault().remove();
    setPairing(null);
  }

  return <SettingsContext.Provider value={{ settings, pairing, loaded, update, link, unlink }}>{children}</SettingsContext.Provider>;
}

export function useSettings() {
  const value = useContext(SettingsContext);
  if (!value) throw new Error("Coach settings are unavailable");
  return value;
}
