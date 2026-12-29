document.querySelectorAll("[data-evidence-picker]").forEach(button => {
  const form = button.form;
  const input = form.elements.namedItem("evidence_file");
  const status = form.querySelector("[data-evidence-picker-status]");
  button.hidden = false;

  button.addEventListener("click", async () => {
    if (button.getAttribute("aria-disabled") === "true") return;
    button.setAttribute("aria-disabled", "true");
    const initialPath = input.value;
    status.textContent = "Opening the local file chooser…";
    try {
      const response = await fetch(button.dataset.evidencePicker, {
        method: "POST",
        headers: {"X-CSRFToken": form.elements.namedItem("csrfmiddlewaretoken").value},
        body: new URLSearchParams({
          kind: "file",
          originating_station: form.elements.namedItem("originating_station").value,
        }),
      });
      const result = await response.json();
      if (result.cancelled) {
        status.textContent = "File chooser cancelled. You can paste the full path.";
      } else if (response.ok && result.resolved && result.path) {
        if (input.value === initialPath) {
          input.value = result.path;
          status.textContent = "Evidence path selected. Review the file before confirming.";
        } else {
          status.textContent = "The path you entered was kept. Choose the file again to replace it.";
        }
      } else {
        status.textContent = "The file chooser could not select a usable file. Try again or paste the full path.";
      }
    } catch {
      status.textContent = "The local file chooser is unavailable. Paste the full path to continue.";
    } finally {
      button.removeAttribute("aria-disabled");
    }
  });
});
