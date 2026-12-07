import type { ButtonHTMLAttributes, Ref } from "react";

type Props = ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "secondary" | "quiet"; ref?: Ref<HTMLButtonElement> };

export function Button({ variant = "secondary", className, type = "button", ...rest }: Props) {
  return <button type={type} className={["btn", variant, className].filter(Boolean).join(" ")} {...rest} />;
}
