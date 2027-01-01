import { useEffect } from "react";
import type { SessionInfo } from "../api";
import ConnectCloud from "../components/cloud/ConnectCloud";
import { shellAction } from "../shell";

// The form on its own: the shell opens it from the startup page through a
// gateway without a library, or on a running backend from its menu.
export default function Connect({ session }: { session: SessionInfo | null }) {
  // Only the Mac app has anything to connect; browsers go to the library.
  const allowed =
    !!session &&
    !session.remote &&
    !!session.capabilities?.some((c) => c === "switch_library" || c === "open_library");

  useEffect(() => {
    if (!allowed) location.replace("/");
  }, [allowed]);
  if (!allowed) return null;

  // The shell navigated here, so it takes the app back: to the library that is
  // open, or to the startup page from a gateway without one.
  const leave = () => shellAction("cancel-connect");

  return (
    <ConnectCloud
      onCancel={leave}
      onSaved={leave}
      onOpen={(library) => shellAction(`open-cloud/${library.id}`)}
    />
  );
}
