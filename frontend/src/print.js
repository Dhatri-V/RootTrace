/** Prints the open page as an A4 report. The browser's own "Save as PDF" makes the file, so it always matches the page. */
export async function printReport(name) {
  const root = document.documentElement;
  const { title } = document;
  const { theme } = root.dataset;
  const closed = [...document.querySelectorAll("main details:not([open])")];
  const undo = () => {
    root.classList.remove("paper");
    if (theme) root.dataset.theme = theme;
    else delete root.dataset.theme;
    for (const item of closed) item.open = false;
    document.title = title;
  };
  root.classList.add("paper");
  root.dataset.theme = "light";
  for (const item of closed) item.open = true;
  document.title = name; // becomes the file name
  window.addEventListener("afterprint", undo, { once: true });
  await new Promise((done) => setTimeout(done, 300)); // the charts redraw at the paper's width
  window.print();
}
