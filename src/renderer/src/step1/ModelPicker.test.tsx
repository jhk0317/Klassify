import { render, screen, within } from "@testing-library/react";
import { contextText, ModelPicker } from "./ModelPicker";

describe("ModelPicker", () => {
  it("leaves out OpenRouter's moving ~latest aliases", () => {
    render(<ModelPicker onPick={() => undefined} models={[
      { id: "~anthropic/claude-fable-latest", context_length: 1000000 },
      { id: "anthropic/claude-haiku-5.5", context_length: 1000000 },
    ]} />);
    const list = screen.getByRole("listbox", { name: "모델 목록" });
    expect(within(list).queryByRole("group", { name: "~anthropic" })).not.toBeInTheDocument();
    expect(within(list).queryByText("claude-fable-latest")).not.toBeInTheDocument();
    expect(within(list).getByRole("option", { name: /claude-haiku-5\.5/ })).toBeInTheDocument();
  });

  it("writes context lengths the way people say them", () => {
    expect(contextText(1048576)).toBe("1M");
    expect(contextText(262144)).toBe("256K");
    expect(contextText(131072)).toBe("128K");
    expect(contextText(1000000)).toBe("1M");
    expect(contextText(1050000)).toBe("1.05M");
    expect(contextText(1024000)).toBe("1.02M");
    expect(contextText(200000)).toBe("200K");
    expect(contextText(null)).toBe("");
  });
});
