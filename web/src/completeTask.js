// Marks a task done, and says so plainly if the server couldn't do it, so a
// Done that didn't happen never looks like one that did.
export async function completeTaskRequest(body) {
  const api = `http://${window.location.hostname}:8000`;
  let problem = "";
  try {
    const res = await fetch(`${api}/complete-task`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      problem = data.detail || "Something went wrong on the server.";
    }
  } catch {
    problem = "Couldn't reach the server.";
  }
  if (problem) alert(`Not marked done. ${problem}`);
  return !problem;
}
