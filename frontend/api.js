// Shared request helpers and messages.

export const MESSAGES = {
  outside_turkey: "Bu nokta Türkiye sınırları dışında. Türkiye içinde bir nokta seçin.",
  sea: "Bu nokta denizde. Kara üzerinde bir nokta seçin.",
  coast: "Bu adres kıyı çizgisine çok yakın. Haritada kara üzerindeki bir noktaya tıklayın.",
  server: "Sunucuya ulaşılamadı. Bağlantınızı kontrol edip tekrar deneyin.",
  generic: "İstek işlenemedi. Birkaç dakika sonra tekrar deneyin.",
  solar: "Güneş verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
  horizon: "Ufuk verisi şu an alınamıyor. Birkaç dakika sonra tekrar deneyin.",
  pv: "Üretim tahmini şu an hesaplanamıyor. Birkaç dakika sonra tekrar deneyin.",
  suggest: "Öneriler şu an alınamıyor. Enter ile arayabilirsiniz.",
  imagery: "Görüntü tarihi şu an alınamıyor.",
};

export async function readJson(response) {
  try {
    return await response.json();
  } catch {
    return {}; // e.g. a plain-text 500: the server was reached, so this is not a network error
  }
}
