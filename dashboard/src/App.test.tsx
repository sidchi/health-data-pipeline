import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";

const twoSources = {
  "2026-01-01": { whoop: { readiness_score: 40 }, oura: { readiness_score: 90 } },
  "2026-01-02": { whoop: { readiness_score: 80 } },
};

const serve = (json: unknown) => () => Promise.resolve(json);

function tile(label: string) {
  const summary = screen.getByRole("definition", {
    name: (_, el) => el.previousElementSibling?.textContent === label,
  });
  return summary.textContent;
}

describe("App", () => {
  it("loads the sample and labels it as synthetic", async () => {
    render(<App fetchJson={serve(twoSources)} />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    expect(await screen.findByText(/Synthetic sample data/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Recovery" })).toBeInTheDocument();
  });

  it("links to the weekly insight reports, and hides the link when unset", async () => {
    const { unmount } = render(<App fetchJson={serve(twoSources)} />);
    expect(await screen.findByRole("link", { name: "Weekly insights" })).toHaveAttribute(
      "href",
      "insights/",
    );
    unmount();

    render(<App fetchJson={serve(twoSources)} insightsUrl="" />);
    await screen.findByRole("combobox", { name: "Source" });
    expect(screen.queryByRole("link", { name: "Weekly insights" })).not.toBeInTheDocument();
  });

  it("defaults to the source with the most days and can switch", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serve(twoSources)} />);
    const select = await screen.findByRole("combobox", { name: "Source" });
    expect(select).toHaveValue("whoop");
    expect(tile("Avg recovery")).toBe("60");

    await user.selectOptions(select, "oura");
    expect(tile("Avg recovery")).toBe("90");
  });

  it("filters the date range", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serve(twoSources)} />);
    await screen.findByRole("combobox", { name: "Source" });
    const range = screen.getByRole("radiogroup", { name: "Date range" });

    await user.click(within(range).getByRole("radio", { name: "7 days" }));
    expect(within(range).getByRole("radio", { name: "7 days" })).toBeChecked();
    expect(tile("Avg recovery")).toBe("60");
    expect(screen.getByLabelText("From")).toHaveValue("2026-01-01");
    expect(screen.getByLabelText("To")).toHaveValue("2026-01-02");
  });

  it("shows a readable error for invalid data", async () => {
    render(<App fetchJson={serve({ schema_version: 1, records: [] })} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/--daily/);
  });

  it("shows a fetch failure", async () => {
    render(<App fetchJson={() => Promise.reject(new Error("GET x failed: 404"))} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("GET x failed: 404");
  });

  it("handles an export with no days", async () => {
    render(<App fetchJson={serve({})} />);
    expect(await screen.findByText("This file has no days with data.")).toBeInTheDocument();
  });

  it("opens a local file without uploading it", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serve(twoSources)} />);
    await screen.findByRole("combobox", { name: "Source" });

    const mine = { "2026-05-01": { oura: { readiness_score: 77 } } };
    const file = new File([JSON.stringify(mine)], "my-daily.json", { type: "application/json" });
    await user.upload(screen.getByLabelText("Open daily.json…"), file);

    expect(await screen.findByText("my-daily.json")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Source" })).toHaveValue("oura");
    expect(tile("Avg recovery")).toBe("77");
  });

  it("reports a broken local file by name", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serve(twoSources)} />);
    await screen.findByRole("combobox", { name: "Source" });
    const file = new File(["{not json"], "broken.json", { type: "application/json" });
    await user.upload(screen.getByLabelText("Open daily.json…"), file);
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Couldn’t load data: broken.json:/);
  });

  const report = (issues: object[]) => ({ version: 1, issues });
  const flagged = {
    check: "plausible_range",
    severity: "error",
    source: "whoop",
    day: "2026-01-02",
    message: "average heart rate above maximum",
    value: null,
  };
  const serveBoth = (quality: unknown) => (url: string) =>
    Promise.resolve(url.endsWith("quality.json") ? quality : twoSources);
  const badges = () => within(screen.getByRole("region", { name: "Data quality" }));

  it("badges the quality issues of the source and dates on screen", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serveBoth(report([flagged]))} />);
    await screen.findByRole("combobox", { name: "Source" });
    expect(badges().getByText(/1 error/)).toBeInTheDocument();
    expect(badges().getByText(/average heart rate above maximum/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-01-01" } });
    expect(badges().getByText(/No quality issues in this view/)).toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Source" }), "oura");
    expect(badges().getByText(/No quality issues in this view/)).toBeInTheDocument();
  });

  it("says so, and still charts, when the report is missing or unreadable", async () => {
    render(<App fetchJson={serveBoth({ version: 99, issues: [] })} />);
    await screen.findByRole("combobox", { name: "Source" });
    expect(badges().getByText("No quality report for this data")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Recovery" })).toBeInTheDocument();
  });

  it("does not carry the sample's report over to a local file", async () => {
    const user = userEvent.setup();
    render(<App fetchJson={serveBoth(report([flagged]))} />);
    await screen.findByRole("combobox", { name: "Source" });
    const input = screen.getByLabelText("Open daily.json…");
    const json = (name: string, body: unknown) =>
      new File([JSON.stringify(body)], name, { type: "application/json" });

    await user.upload(input, json("daily.json", twoSources));
    expect(await badges().findByText("No quality report for this data")).toBeInTheDocument();

    await user.upload(input, [
      json("daily.json", twoSources),
      json("quality.json", report([{ ...flagged, severity: "warning" }])),
    ]);
    expect(await badges().findByText(/1 warning/)).toBeInTheDocument();

    await user.upload(input, json("quality.json", report([])));
    expect(await screen.findByRole("alert")).toHaveTextContent(/pick daily.json too/);
  });

  it("filters by custom dates and unchecks the presets", async () => {
    render(<App fetchJson={serve(twoSources)} />);
    await screen.findByRole("combobox", { name: "Source" });
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-01-02" } });
    expect(tile("Avg recovery")).toBe("80");
    const range = screen.getByRole("radiogroup", { name: "Date range" });
    expect(within(range).queryByRole("radio", { checked: true })).not.toBeInTheDocument();
  });

  it("re-pairs the strain scatter when the lag changes", async () => {
    const user = userEvent.setup();
    render(
      <App
        fetchJson={serve({
          "2026-01-01": { whoop: { strain: 12, readiness_score: 40 } },
          "2026-01-02": { whoop: { strain: 9, readiness_score: 80 } },
        })}
      />,
    );
    const card = within(await screen.findByRole("figure", { name: "Strain and recovery" }));
    const lag = card.getByRole("combobox", { name: "Recovery" });
    expect(lag).toHaveValue("1");
    expect(card.getByRole("status")).toHaveTextContent("1 paired day; r needs at least 7");

    await user.selectOptions(lag, "0");
    expect(card.getByRole("status")).toHaveTextContent("2 paired days");
    const sleep = screen.getByRole("figure", { name: "Sleep and recovery" });
    expect(within(sleep).getByRole("combobox", { name: "Recovery" })).toHaveValue("0");
  });
});
