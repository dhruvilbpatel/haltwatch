import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { SecretOnceDialog } from "@/components/common/secret-once-dialog";

function Harness({ onClose }: { onClose: () => void }) {
  const [secret, setSecret] = useState<string | null>("hwk_live_secret_123");
  return (
    <SecretOnceDialog
      secret={secret}
      title="Your new API key"
      onClose={() => {
        setSecret(null);
        onClose();
      }}
    />
  );
}

test("shows the secret once and forgets it on close", async () => {
  const user = userEvent.setup();
  const onClose = vi.fn();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  render(<Harness onClose={onClose} />);
  expect(screen.getByTestId("secret-value")).toHaveTextContent("hwk_live_secret_123");
  expect(screen.getByText("You won't see this again.")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith("hwk_live_secret_123");
  expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Done" }));
  expect(onClose).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("hwk_live_secret_123")).not.toBeInTheDocument();
});

test("escape closes it too", async () => {
  const user = userEvent.setup();
  const onClose = vi.fn();
  render(<Harness onClose={onClose} />);
  await user.keyboard("{Escape}");
  expect(onClose).toHaveBeenCalledTimes(1);
});
