import { createRef } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import { Field, Input, Select, Textarea } from "./Field";

describe("Field", () => {
  it("ties a real label to the input with htmlFor", () => {
    render(<Field label="Server address"><Input /></Field>);
    const input = screen.getByRole("textbox", { name: "Server address" });
    const label = screen.getByText("Server address");
    expect(label.tagName).toBe("LABEL");
    expect(label).toHaveAttribute("for", input.id);
    expect(input.id).not.toBe("");
    expect(input).toHaveClass("ui-control");
    expect(input).not.toHaveAttribute("aria-invalid");
  });

  it("uses the id it is given, and describes the control with its help text", () => {
    render(<Field id="server-url" label="Server address" help="Starts with http:// or https://"><Input /></Field>);
    const input = screen.getByRole("textbox", { name: "Server address" });
    expect(input).toHaveAttribute("id", "server-url");
    expect(input).toHaveAccessibleDescription("Starts with http:// or https://");
  });

  it("marks the control invalid and reads the error first", () => {
    render(<Field label="Port" help="A number from 1 to 65535" error="That isn't a port number."><Input /></Field>);
    const input = screen.getByRole("textbox", { name: "Port" });
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("That isn't a port number. A number from 1 to 65535");
  });

  it("keeps a hidden label as the accessible name", () => {
    render(<Field label="Thread" hideLabel><Select defaultValue="b"><option value="a">One</option><option value="b">Two</option></Select></Field>);
    const select = screen.getByRole("combobox", { name: "Thread" });
    expect(select).toHaveValue("b");
    expect(screen.getByText("Thread")).toHaveClass("ui-visually-hidden");
  });

  it("labels a textarea, passes its ref and reports changes", () => {
    const ref = createRef<HTMLTextAreaElement>();
    const onChange = vi.fn();
    render(<Field label="Message Seraph"><Textarea ref={ref} onChange={onChange} /></Field>);
    const textarea = screen.getByRole("textbox", { name: "Message Seraph" });
    expect(ref.current).toBe(textarea);
    fireEvent.change(textarea, { target: { value: "Hello" } });
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(textarea).toHaveClass("ui-control", "ui-control--textarea");
  });

  it("finds the control inside a layout row", () => {
    render(<Field label="Message"><div><Textarea /><button type="submit">Send</button></div></Field>);
    expect(screen.getByRole("textbox", { name: "Message" })).toBeInTheDocument();
  });

  it("passes disabled to the control", () => {
    render(<Field label="Name"><Input disabled /></Field>);
    expect(screen.getByRole("textbox", { name: "Name" })).toBeDisabled();
  });

  it("gives two fields different ids", () => {
    render(<><Field label="First"><Input /></Field><Field label="Second"><Input /></Field></>);
    expect(screen.getByRole("textbox", { name: "First" }).id).not.toBe(screen.getByRole("textbox", { name: "Second" }).id);
  });

  it("keeps a standalone control's own id and description", () => {
    render(<><label htmlFor="own">Own</label><Input id="own" aria-describedby="own-hint" /><p id="own-hint">Hint</p></>);
    const input = screen.getByRole("textbox", { name: "Own" });
    expect(input).toHaveAccessibleDescription("Hint");
  });
});
