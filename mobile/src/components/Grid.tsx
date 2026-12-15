import { Pressable, Text, View } from "react-native";
import { useColors, type Palette } from "../theme";
import type { Book, Cell, Overview, Step } from "../types";
import { Body, Button, Card, Label } from "./ui";

/**
 * Where you are: exercises down the side, the last seven days across, a colour
 * per day (same rules as the web grid). Tapping today's orange or red square
 * starts that exercise.
 */

const BOOK: Record<Book, string> = { principles: "PRINCIPLES", maltz: "PSYCHO-CYBERNETICS" };
const WEEKDAY = ["M", "T", "W", "T", "F", "S", "S"];

function cellStyle(cell: Cell, c: Palette) {
  switch (cell) {
    case "done":
      return { backgroundColor: c.ok };
    case "due":
      return { backgroundColor: c.due };
    case "missed":
      return { backgroundColor: c.miss };
    case "rest":
      return { backgroundColor: c.lineStrong };
    default:
      return { borderWidth: 1, borderColor: c.line };
  }
}

const WORD: Record<Cell, string> = { done: "done", due: "due today", missed: "missed", rest: "rest day", none: "nothing due" };

function dayParts(day: string) {
  const [y, m, d] = day.split("-").map(Number);
  return { weekday: WEEKDAY[(new Date(y, m - 1, d, 12).getDay() + 6) % 7], date: d };
}

export function Grid({ data, onStart, onAsk }: { data: Overview; onStart: (s: Pick<Step, "prompt" | "mode" | "threadId">) => void; onAsk: () => void }) {
  const c = useColors();
  const days = data.days.slice(-7);
  const offset = data.days.length - days.length;
  const tone = { ok: c.ok, due: c.due, behind: c.miss, quiet: c.faint } as const;

  return (
    <View>
      <Label>Where you are</Label>
      <Card style={{ gap: 12 }}>
        {data.next && (
          <View style={{ gap: 8, paddingBottom: 12, borderBottomWidth: 1, borderBottomColor: c.line }}>
            <Body muted size={13}>
              Next
            </Body>
            <Body>{data.next.text}</Body>
            <Button title="Start" onPress={() => onStart(data.next!)} />
          </View>
        )}

        <View style={{ flexDirection: "row" }}>
          <View style={{ flex: 1 }} />
          {days.map((d) => {
            const { weekday, date } = dayParts(d);
            const today = d === data.today;
            return (
              <View key={d} style={{ width: 24, alignItems: "center" }}>
                <Text style={{ fontSize: 10.5, color: today ? c.ink : c.faint, fontWeight: today ? "700" : "400" }}>{weekday}</Text>
                <Text style={{ fontSize: 10.5, color: today ? c.ink : c.faint, fontWeight: today ? "700" : "400" }}>{date}</Text>
              </View>
            );
          })}
        </View>

        {(["principles", "maltz"] as Book[]).map((book) => {
          const rows = data.rows.filter((r) => r.book === book);
          if (!rows.length) return null;
          return (
            <View key={book} style={{ gap: 8 }}>
              <Text style={{ fontSize: 11, color: c.faint, fontWeight: "600", letterSpacing: 0.5 }}>{BOOK[book]}</Text>
              {rows.map((row) => {
                const step = data.behind.find((b) => b.exercise === row.id);
                return (
                  <View key={row.id} style={{ flexDirection: "row", alignItems: "center" }}>
                    <View style={{ flex: 1, paddingRight: 6 }}>
                      <Text style={{ fontSize: 14.5, color: c.ink }}>{row.label}</Text>
                      <Text style={{ fontSize: 12, color: tone[row.tone] }}>{row.summary}</Text>
                    </View>
                    {row.cells.slice(offset).map((cell, i) => {
                      const day = days[i];
                      const actionable = day === data.today && (cell === "due" || cell === "missed") && step;
                      const square = <View style={[{ width: 16, height: 16, borderRadius: 5 }, cellStyle(cell, c)]} />;
                      return (
                        <View key={day} style={{ width: 24, alignItems: "center" }}>
                          {actionable ? (
                            <Pressable accessibilityRole="button" accessibilityLabel={`${row.label}: ${WORD[cell]}. Start it`} hitSlop={6} onPress={() => onStart(step)}>
                              {square}
                            </Pressable>
                          ) : (
                            <View accessibilityLabel={`${row.label}, ${day}: ${WORD[cell]}`}>{square}</View>
                          )}
                        </View>
                      );
                    })}
                  </View>
                );
              })}
            </View>
          );
        })}

        <Button kind="quiet" title="Where am I?" onPress={onAsk} />
      </Card>
    </View>
  );
}
