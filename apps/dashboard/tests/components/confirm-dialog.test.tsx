import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ComponentProps } from "react";
import { ConfirmDialog } from "@/components/common/confirm-dialog";

function setup(props: Partial<ComponentProps<typeof ConfirmDialog>> = {}) {
  const onConfirm = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <ConfirmDialog
      open
      onOpenChange={onOpenChange}
      title="Revoke key?"
      description="Agents using it stop at once."
      confirmLabel="Revoke"
      destructive
      onConfirm={onConfirm}
      {...props}
    />,
  );
  return { onConfirm, onOpenChange, user: userEvent.setup() };
}

test("confirms and cancels", async () => {
  const { onConfirm, onOpenChange, user } = setup();
  expect(screen.getByRole("alertdialog", { name: "Revoke key?" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Revoke" }));
  expect(onConfirm).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(onOpenChange).toHaveBeenCalledWith(false);
});

test("typed confirmation must match exactly", async () => {
  const { onConfirm, user } = setup({ confirmText: "Main", confirmLabel: "Archive" });
  const button = screen.getByRole("button", { name: "Archive" });
  expect(button).toBeDisabled();
  await user.type(screen.getByLabelText("Type Main to confirm"), "main");
  expect(button).toBeDisabled();
  await user.clear(screen.getByLabelText("Type Main to confirm"));
  await user.type(screen.getByLabelText("Type Main to confirm"), "Main");
  expect(button).toBeEnabled();
  await user.click(button);
  expect(onConfirm).toHaveBeenCalledTimes(1);
});

test("pending disables the confirm button", () => {
  setup({ pending: true });
  expect(screen.getByRole("button", { name: "Revoke" })).toBeDisabled();
});
