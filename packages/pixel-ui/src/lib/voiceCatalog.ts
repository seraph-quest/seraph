import type { VoiceMetadataItem } from "../types";

export const STATIC_VOICE_CATALOG: Readonly<Record<string, VoiceMetadataItem>> = {
  af_heart: {
    id: "af_heart",
    label: "Heart (Warm US)",
    accent: "American",
    tone: "Warm & expressive",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  af_bella: {
    id: "af_bella",
    label: "Bella (Bright US)",
    accent: "American",
    tone: "Bright & clear",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  af_nicole: {
    id: "af_nicole",
    label: "Nicole (Calm US)",
    accent: "American",
    tone: "Soft & calm",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  af_sarah: {
    id: "af_sarah",
    label: "Sarah (Steady US)",
    accent: "American",
    tone: "Balanced & conversational",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  af_sky: {
    id: "af_sky",
    label: "Sky (Light US)",
    accent: "American",
    tone: "Light & upbeat",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  am_adam: {
    id: "am_adam",
    label: "Adam (Grounded US)",
    accent: "American",
    tone: "Deep & steady",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  am_michael: {
    id: "am_michael",
    label: "Michael (Clear US)",
    accent: "American",
    tone: "Crisp & neutral",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  bf_emma: {
    id: "bf_emma",
    label: "Emma (Warm UK)",
    accent: "British",
    tone: "Warm & articulate",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  bf_isabella: {
    id: "bf_isabella",
    label: "Isabella (Gentle UK)",
    accent: "British",
    tone: "Gentle & composed",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  bm_george: {
    id: "bm_george",
    label: "George (Classic UK)",
    accent: "British",
    tone: "Rich & calm",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  bm_lewis: {
    id: "bm_lewis",
    label: "Lewis (Clear UK)",
    accent: "British",
    tone: "Direct & measured",
    primary_locale: "en",
    supported_locales: ["en"],
  },
  ff_siwis: {
    id: "ff_siwis",
    label: "Siwis (French)",
    accent: "French",
    tone: "Natural & smooth",
    primary_locale: "fr",
    supported_locales: ["fr"],
  },
  ef_dora: {
    id: "ef_dora",
    label: "Dora (Spanish)",
    accent: "Spanish",
    tone: "Warm & clear",
    primary_locale: "es",
    supported_locales: ["es"],
  },
  em_alex: {
    id: "em_alex",
    label: "Alex (Spanish)",
    accent: "Spanish",
    tone: "Steady & clear",
    primary_locale: "es",
    supported_locales: ["es"],
  },
  jf_alpha: {
    id: "jf_alpha",
    label: "Alpha (Japanese)",
    accent: "Japanese",
    tone: "Clear & polite",
    primary_locale: "ja",
    supported_locales: ["ja"],
  },
  zf_xiaobei: {
    id: "zf_xiaobei",
    label: "Xiaobei (Mandarin)",
    accent: "Mandarin",
    tone: "Bright & natural",
    primary_locale: "zh",
    supported_locales: ["zh"],
  },
  pf_dora: {
    id: "pf_dora",
    label: "Dora (Portuguese)",
    accent: "Portuguese",
    tone: "Warm & natural",
    primary_locale: "pt",
    supported_locales: ["pt"],
  },
  if_sara: {
    id: "if_sara",
    label: "Sara (Italian)",
    accent: "Italian",
    tone: "Clear & expressive",
    primary_locale: "it",
    supported_locales: ["it"],
  },
};

const PREFIX_LOCALE: Readonly<Record<string, { accent: string; locale: string }>> = {
  a: { accent: "American", locale: "en" },
  b: { accent: "British", locale: "en" },
  e: { accent: "Spanish", locale: "es" },
  f: { accent: "French", locale: "fr" },
  h: { accent: "Hindi", locale: "hi" },
  i: { accent: "Italian", locale: "it" },
  j: { accent: "Japanese", locale: "ja" },
  p: { accent: "Portuguese", locale: "pt" },
  z: { accent: "Mandarin", locale: "zh" },
};

const SAMPLE_PHRASES: Readonly<Record<string, string>> = {
  en: "Hello, I am Seraph. Ready when you are.",
  fr: "Bonjour, je suis Seraph. Pret quand tu veux.",
  es: "Hola, soy Seraph. Listo cuando quieras.",
  pl: "Czesc, jestem Seraph. Jestem gotowy.",
  de: "Hallo, ich bin Seraph. Bereit, wenn du es bist.",
  it: "Ciao, sono Seraph. Pronto quando vuoi.",
  pt: "Ola, eu sou Seraph. Pronto quando quiser.",
  ja: "こんにちは、セラフです。",
  zh: "你好，我是 Seraph。",
};

export function describeVoiceItem(
  voiceId: string,
  serverMetadata?: ReadonlyArray<VoiceMetadataItem>,
): VoiceMetadataItem {
  const cleanId = voiceId.trim();
  const fromServer = serverMetadata?.find((item) => item.id === cleanId);
  if (fromServer) return fromServer;
  const known = STATIC_VOICE_CATALOG[cleanId];
  if (known) return known;
  const hint = PREFIX_LOCALE[cleanId.slice(0, 1).toLowerCase()] ?? { accent: "Voice", locale: "en" };
  const pretty = cleanId
    .split("_")
    .slice(1)
    .join(" ")
    .replace(/-/g, " ")
    .trim();
  const title = pretty ? pretty.charAt(0).toUpperCase() + pretty.slice(1) : cleanId;
  return {
    id: cleanId,
    label: `${title} (${hint.accent})`,
    accent: hint.accent,
    tone: "Standard",
    primary_locale: hint.locale,
    supported_locales: [hint.locale],
  };
}

export function resolveVoiceCatalog(
  voiceIds: ReadonlyArray<string>,
  serverMetadata?: ReadonlyArray<VoiceMetadataItem>,
): VoiceMetadataItem[] {
  const seen = new Set<string>();
  const out: VoiceMetadataItem[] = [];
  for (const id of voiceIds) {
    const clean = id.trim();
    if (!clean || seen.has(clean)) continue;
    seen.add(clean);
    out.push(describeVoiceItem(clean, serverMetadata));
  }
  return out;
}

export function formatVoiceOptionLabel(item: VoiceMetadataItem): string {
  return `${item.label} — ${item.tone}`;
}

export function getVoiceLanguageMismatchWarning(
  voiceId: string,
  language: string,
  serverMetadata?: ReadonlyArray<VoiceMetadataItem>,
): string | null {
  const normalizedLang = language.trim().toLowerCase().split("-")[0];
  if (!normalizedLang || normalizedLang === "auto") return null;
  const meta = describeVoiceItem(voiceId, serverMetadata);
  if (meta.supported_locales.includes(normalizedLang) || meta.primary_locale === normalizedLang) {
    return null;
  }
  return `${meta.label} is tuned for ${meta.primary_locale.toUpperCase()}, not ${normalizedLang.toUpperCase()}.`;
}

export function samplePhraseForLanguage(language: string): string {
  const normalizedLang = language.trim().toLowerCase().split("-")[0];
  return SAMPLE_PHRASES[normalizedLang] ?? SAMPLE_PHRASES.en;
}
