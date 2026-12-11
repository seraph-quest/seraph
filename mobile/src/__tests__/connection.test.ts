import { coachURL, parsePairing, tailnetOrigin } from "../connection";

const origin = "https://seraph.example.ts.net";
const pair = { origin, pairing_id: `pairing-${"1".repeat(32)}`, credential: "z".repeat(43) };

test("pairs an exact Tailnet HTTPS authority and Coach path", () => {
  expect(parsePairing(JSON.stringify(pair))).toEqual(pair);
  expect(coachURL(pair, "/api/coach/journal/records?kind=pain"))
    .toBe(`${origin}/api/coach/journal/records?kind=pain`);
});

test.each([
  "http://seraph.example.ts.net",
  "https://192.168.1.1",
  "https://seraph.example.ts.net:9999",
  "https://seraph.example.ts.net@public.example",
  "https://seraph.example.ts.net/public",
  "https://seraph.example.ts.net#secret",
])("rejects alternate pairing authority %s", value => {
  expect(() => tailnetOrigin(value)).toThrow("Tailscale HTTPS");
});

test.each([
  "//public.example/api/coach/journal/records",
  "/api/settings",
  "/api/coach/../settings",
  "/api/coach/%2e%2e/settings",
  "/api/coach/\\public.example",
])("rejects credential requests outside the private path %s", path => {
  expect(() => coachURL(pair, path)).toThrow("outside Coach");
});

test("rejects credential or pairing values that could alter a header", () => {
  expect(() => parsePairing(JSON.stringify({ ...pair, credential: "abc\r\n" }))).toThrow("invalid");
});
