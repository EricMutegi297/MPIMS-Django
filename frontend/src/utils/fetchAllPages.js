const PAGE_SIZE = 100;

export async function fetchAllPages(fetchPage, params = {}) {
  const items = [];
  let page = 1;

  while (true) {
    const response = await fetchPage({ ...params, page, page_size: PAGE_SIZE });
    const data = response?.data;
    if (Array.isArray(data)) {
      items.push(...data);
      break;
    }

    const results = Array.isArray(data?.results) ? data.results : [];
    items.push(...results);
    if (!data?.next || results.length === 0) break;
    page += 1;
  }

  return items;
}
