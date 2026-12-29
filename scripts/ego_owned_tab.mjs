// Each service run works in a new Ego Lite space of its own. The space shares
// the browser profile, so the principal's sign-ins apply, but it never touches
// the principal's windows or tabs. Finishing the run closes the space; a tab
// left for a person to sign in keeps only that space open.
export async function openOwnedTab({taskSpace}) {
  const task = await taskSpace(`CEO Agent ${Date.now()}-${Math.random().toString(36).slice(2, 8)}`);
  let page;
  async function close({pageClosed = false, keepPage = false} = {}) {
    const keep = keepPage && !pageClosed && page ? [page.label] : [];
    try {
      await task.finish({keep});
    } catch {
      // Retry only cleanup of this space, never the page action.
      await new Promise(resolve => setTimeout(resolve, 500));
      await task.finish({keep});
    }
  }
  try {
    page = (await task.pages())[0] || await task.newPage();
    // A new space opens on the browser's new-tab page; start from a blank one.
    if (await page.url() !== "about:blank") await page.goto("about:blank");
    return {page, close, otherTabs: async () => (await task.tabs()).filter(tab => tab.label !== page.label)};
  } catch (error) {
    await close();
    throw error;
  }
}
