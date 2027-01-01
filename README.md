# LLM Chat System - 高度なAI協働システム

このシステムは、複数のAIが協力して問題解決を行う革新的なチャットシステムです。

> **MultiRoleStudio**（`studio/` + `MultiRoleStudio.py`）が現行のメイン UI です。  
> 旧 `Chat.py` / `MultiRoleChat.py` 系は廃止しました。必要な場合はタグ `legacy-ui-pre-migration` から取り出せます。

## 🎙️ MultiRoleStudio とは

複数の LLM にそれぞれ役割（人材）を与え、会議・議論・企画・開発・ニュース番組のような会話を、設定ファイル（JSON）だけで組み立てて実行します。結果は、テキストで読めるほか、VOICEVOX で音声にして、ラジオ番組のように聴けます。

あなたが経営者、人事、プロジェクトマネージャー、プロデューサーになったつもりで、AI の組織を組み上げて、動かしてみませんか。人材を選び、役割を決め、進め方（ワークフロー）を書けば、会議や番組、プログラミングの仕事が動き出します。

**デモ動画**（画像をクリックすると YouTube で開きます。ニュース番組、セッションレポート、文脈機能、設定編集、LLM / VOICEVOX のベンチマークなどを紹介。作り方は [デモの実行と録画](docs/MultiRoleStudio/demo.md)）:

[![MultiRoleStudio デモ動画](https://img.youtube.com/vi/By2xiWEttPQ/hqdefault.jpg)](https://youtu.be/By2xiWEttPQ)

[▶ YouTube で見る](https://youtu.be/By2xiWEttPQ)

### 4 つの部品（すべて JSON）

| 部品 | 役割 |
|---|---|
| 組織（`organizations/`） | 番組・会議の目的、方針、参加する人材、使うワークフロー |
| 人材（`talents/`） | 人物の性格と、話し方の指示（LLM は問わない） |
| ワークフロー（`workflows/`） | 発言の順序。直列・並列・ループ（合格や結論が出るまで繰り返す）を組み合わせる |
| 割り当て（`model_mapping.json` / `voice_mapping.json`） | 人材ごとの LLM（Claude、Gemini、GPT、Groq など）と、VOICEVOX の声 |

部品を差し替えるだけで、別の番組や会議になります。共有・育成するのは、数 KB の設定ファイルです。

### 仕組みと必要なもの

- **コアは LangChain**: LLM との接続は LangChain（`langchain-core` と、各社のプロバイダーパッケージ）で行います。人材ごとに、OpenAI、Anthropic、Gemini、Groq、Mistral などの LLM を選べます。
- **LLM の API キーが必要**: LLM はクラウドの API を呼びます。使うサービスの API キーを環境変数に設定してください（少なくとも 1 つ。設定方法は[クイックスタート](#-クイックスタート)）。API の利用料は、各サービスにかかります。
- **ローカル LLM・GPU・Docker は不要**: Python（3.13 推奨）と `pip install -r requirements.txt` で動きます。
- **VOICEVOX は任意**: 読み上げ（音声）を使うときだけ必要です。

### 使い方の例（同梱の組織）

同梱の組織は、そのまま試せるほか、人材やワークフローを差し替えて、自分の用途に合わせられます。

| 用途 | 組織 | 内容 |
|---|---|---|
| 🗂️ 秘書デスク | `assistant_desk` | つむぎが依頼に合う組織を提案し、確認後に呼び出します（[使い方](#秘書デスク試用版)） |
| 📰 ニュース・時事解説 | `broadcast_studio` | 事実を扱うので、いきなり話させません。ディレクター（みどり）がウェブ検索で下調べをして、使える出典の一覧を作り、出演者が議論したあと、放送後に出典と日付を点検します |
| 🏕️ キャラクターエンタメ | `nokuru` | 野外活動サークルの 4 人（元気なひなた、部長のかえで、のんびりした関西弁のさつき、ゲストのゆき）が、キャンプの企画を話し合います。会話の脱線や、アドリブも楽しみのうちです |
| 🏢 会社・コンサルティング | `default_company`、`consulting_firm`、`tech_startup` | 企画、分析、デザイン、プログラマー、マーケティング、秘書などの職種の人材が、事業計画、製品開発、市場調査、戦略立案を、順に検討して、議事をまとめます |
| 💻 開発チーム | `tech_startup`、`codecraft_collective`、`studio_dev` | 設計、実装、レビュー、テストの役割で、コードを書き、合格が出るまで繰り返します。成果物は `sandbox/` に保存され、採用すると作業ツリーへ反映してコミットできます（`studio_dev` は、MultiRoleStudio 自身の改善） |
| ⚖️ 意思決定の支援 | `decision_balance_org`、`groq_fast_discussion` | 楽観と悲観の視点を並べて判断を助けます。Groq の高速な推論で、素早く議論する構成もあります |
| 💡 アイデア出し | `creative_org` | 常識にとらわれない発想や、未来のシナリオを、複数の人材で出し合います |
| 🎓 クイズ・AI の評価 | `quiz_evaluation` | AI・技術分野のクイズで、複数のモデルを競わせて、性能を比べます |

`consulting_firm` の「戦略策定」は読み上げやすいよう、４人の各発言を250文字程度・要点３つ以内にまとめるよう指示します。実際の長さはモデルにより異なります。

### 主な機能

- **読み上げ**: VOICEVOX のエンジンを複数台指定すると、文単位で、空いているエンジンに振り分けて並列に合成します。保存した音声は、タイミング再生で聴き直せて、声を変えたときは、「音声を作り直して再生」で作り直せます。誤読は、LLM が候補を見つけて、未承認の辞書（`voice_dictionary.pending.json`）に入れ、本登録は人が承認します。詳しくは、[ニュース番組と読み上げ（VOICEVOX）](#ニュース番組と読み上げvoicevox) を参照してください。
- **記録・レポート・再開**: 会話は `sessions/` に保存され、発言の流れを Mermaid の図で示した Markdown のレポートを見たり、エクスポートしたりできます。過去のセッションは、分岐セッションとして再開できます。
- **議事録**: セッションから、決定事項などをまとめた議事録を、`minutes/<組織>/<テーマ>.json` と `.md` に作ります。上書きで最新を保ち、版の履歴は Git で見る方式です。
- **成果物の採用**: 開発系のワークフローが出力したコードは、`sandbox/` に保存され、採用すると作業ツリーへ反映して、Git にコミットできます。
- **画像添付・画面撮影（Web）**: 画像対応モデルの観察結果を、会議の参加者にテキストで共有します。詳しくは[画像添付と画面撮影](#画像添付と画面撮影web)を参照してください。
- **費用の表示**: 発言ごとの費用と、セッション終了時のモデル別の集計表（回数・トークン・費用）を表示します。費用は、`model_costs.csv` の単価から計算した推定値で、単価（目安）は、自分で設定・更新できます。単価を更新していないと、実際の請求と差が出ます。**単価の単位は 1K（1,000）トークンあたりの米ドル**です（100 万トークンあたりの価格は 1000 で割って入れる）。`model_costs.csv` にないモデルは既定単価（`default` 行）で概算され、ベンチマークでは「単価未登録」と警告します。**Opper 経由（`provider` 列が `Opper` の行）は、単価に Opper のプラットフォーム手数料 3%（従量課金プラン）を上乗せして表示します**（率は `studio/logging.py` の `PROVIDER_FEE_RATES`。単価表の値は公式のままです）。プロバイダー側のウェブ検索の課金などは含みません。通貨は `currency` 列（`USD`、`JPY`）で、空欄は `USD` です。円のモデルは `¥` で表示し、セッションの合計は `total_cost`（USD）と `total_cost_other`（他の通貨、通貨別）に分けます（通貨をまたいでは合算しません）。

設計の詳細は、[設計書](docs/MultiRoleStudio/design.md) を参照してください。

## 🎯 主要コンポーネント

### MultiRoleStudio - マルチロール基盤（Phase 1〜3）

[設計書](docs/MultiRoleStudio/design.md) に沿って構築中。

**Phase 進捗一覧（正本）:** [design.md §9.0](docs/MultiRoleStudio/design.md#90-phase-進捗一覧正本)  
**開発チーム通信欄:** [handoff/current.md](handoff/current.md)（Composer ↔ Copilot ↔ オーナー。[handoff/README.md](handoff/README.md)）

<details>
<summary>Phase 一覧（§9.0 と同内容・折りたたみ）</summary>

| Phase | 状態 | 概要 |
|---|---|---|
| 1 | ✅ | 1人 CLI |
| 2 | ✅ | 複数人 serial / parallel |
| 3 | ✅ | loop / meeting / dev / sandbox |
| 4a〜4f | ✅ | Web UI（チャット・設定・添付・mapping・セッション・bindings） |
| 5a〜5f | ✅ | 再開・議事録・採用・user_context・割り込み・samples |
| 5g | ✅ | 旧版移行（§9.2） |
| 5h | ✅ | studio_dev（§10.4） |
| 6 | 🔶 | user_context RAG（D.10）✅。VOICEVOX 読み上げ（§7.9）✅。Zenn 草稿は未着手 |
| — | ✅ | セッション動画録画（保存済み再生・ライブ Web UI、§7.10） |
| 7〜9 | ⬜ | 考査・運用・外部連携 |

</details>

#### セットアップ

solo のサンプルは Groq の実モデルを指定しています。利用には `GROQ_API_KEY` が必要で、実行時に費用が発生する場合があります。コピー後、利用可能なプロバイダーとモデルに変更できます。API を使わずに試す場合は `solo_bot` を `{"assistant": "mock"}` に変更してください。ウェブ検索を使う場合は、人材の `web_search` を `true` にし、起動時にもウェブ検索を有効にします。

Strata を使う場合は、[Strata 接続例](#strata-接続例)を参照してください。

```bash
pip install -r requirements.txt          # .venv13 推奨
cp organizations/solo/model_mapping.example.json organizations/solo/model_mapping.json
cp organizations/trio/model_mapping.example.json organizations/trio/model_mapping.json
cp organizations/nokuru/model_mapping.example.json organizations/nokuru/model_mapping.json
cp organizations/studio_dev/model_mapping.example.json organizations/studio_dev/model_mapping.json
# 実 LLM 用（model は ai_assistants_config.json の models から引用）
# cp organizations/trio/model_mapping.providers.example.json organizations/trio/model_mapping.json
# nokuru も同様に organizations/nokuru/model_mapping.json を編集（hinata/satsuki/kaede ごとに assistant + model）
```

#### Strata 接続例

Strata の構築例は [GTX 1070 Ti 2枚での Strata 実験記事](https://zenn.dev/tsukitsukiss/articles/strata-gtx1070ti-local-llm)を参照してください。以下は MultiRoleStudio から OpenAI 互換 API に接続する例です。

1. HTTPS の接続先を用意します。確認した構成では Caddy が `https://192.168.1.41:8443` で HTTPS を受け、Strata の HTTP ポート `8080` に中継します。アプリからの通信はブラウザではなく、MultiRoleStudio を実行するマシンから行われます。接続先は環境に合わせてください。
2. `ai_assistants_config.json` の `Strata` に OpenAI 互換の `base_url`（上記構成なら `https://192.168.1.41:8443/v1`）と使用するモデル名を設定します。`api_key_env` は `STRATA_API_KEY` です。Strata 側でMCP検索サーバーを設定し、MultiRoleStudio の設定では `web_search: true` と `web_search_extra_body: {"strata_mcp": true}` を指定します。Strata API の `strata_mcp` オプションによって、検索処理はStrataサーバー上のMCPに委譲されます。
3. API キーを、MultiRoleStudio 起動プロセスが参照できる環境変数 `STRATA_API_KEY` に設定します。キーの値はリポジトリや公開資料に記載しないでください。
4. HTTPS 証明書の発行元 CA を **MultiRoleStudio 実行環境**で信頼させます。証明書の名前または IP アドレスも接続先と一致する必要があります。Caddy の `tls internal` を使う場合は、そのルート CA を安全な経路で確認し、実行環境の信頼ストアに登録します。ブラウザで警告を承認しても Python には引き継がれません。ブラウザ側から直接 HTTPS にアクセスする場合は、ブラウザ側でも別途信頼設定が必要です。
5. Linux でシステム CA バンドルを更新しても Python の証明書検証に失敗する場合は、Web の起動前に次を設定します（パスは環境に応じて変更）。CA バンドルには通常の外部サービスにも必要な CA を含めてください。

   ```bash
   export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
   ```

6. `organizations/solo/model_mapping.json` の `solo_bot` を次のように変更します。ファイルがない場合は `model_mapping.example.json` から作成できますが、**既存ファイルを上書きしないよう注意**してください。この割当ファイルは Git 管理外です。

   ```json
   {
     "solo_bot": {
       "assistant": "Strata",
       "model": "qwen3.8-flash-next-iq3_s",
       "web_search": true
     }
   }
   ```

7. Web の「ウェブ検索」チェックをオンにして送信します。オフの場合は検索せず、オンでも `model_mapping.json` の割当が `true` でない人材は検索しません。確認済み環境では回答と VOICEVOX による読み上げが動作しました。モデルの単価が `model_costs.csv` に未登録の場合、表示費用は既定単価による概算であり、Strata の実費ではありません。

#### 秘書デスク（試用版）

組織 `assistant_desk` の人材「つむぎ」が、利用可能な組織とワークフローから候補を提案します。`call` は処理後に秘書に戻り、`jump` は移動先で会話を続けます。通常の対話として回答・質問する場合もあります。

1. `organizations/assistant_desk/model_mapping.json` がない場合は、同じフォルダーの `model_mapping.example.json` をコピーし、利用可能な LLM とモデルを指定します。既存の割り当ては上書きしないでください。秘書と呼び出し先それぞれに必要な API キーを、起動するプロセスの環境変数に設定します。
2. Web を再起動して組織 `assistant_desk`、ワークフロー `assistant_route` を選ぶか、以下で起動します。ターミナルでも同様に操作できます。

   ```bash
   python MultiRoleStudioWeb.py --org assistant_desk --workflow assistant_route
   python MultiRoleStudioCLI.py --org assistant_desk --workflow assistant_route
   ```

3. 依頼を送信し、提案された操作・組織・ワークフロー・依頼内容を確認して「承認」または「取消」と入力します。確認中に「候補」と入力すると一覧を表示し、`選択 2` または `2` のように番号で選べます。取り消した後は「別の案」と入力すると、取り消した候補を除いた一覧から選べます。変更後は再表示された内容を改めて承認してください。
4. 動作や依頼内容も変えるには `選択 2 jump | 修正した依頼内容`、または `変更 call solo - | 修正した依頼内容` と入力します。`-` は直接送信です。

引き継ぐのは確認された依頼内容だけで、添付ファイル・ユーザーコンテキスト・RAG は渡しません。ウェブ検索は現在の設定に従います。提案や確認結果、親子セッションは記録されます。呼び出し先を変更すると別セッションが作られます。

つむぎの提案文はチャットに表示され、読み上げを有効にすると同じ文を読み上げます。呼び出し先ではその組織の声と辞書に切り替わります。音声とタイムラインは組織ごとのセッションに保存されます。つむぎの設定例は Groq の `openai/gpt-oss-120b` で、`GROQ_API_KEY` が必要です。Groq は外部サービスに依頼内容を送信し、利用料が発生する場合があります。

Call 後は結果を再度読み上げず、秘書に戻ります。次の依頼では呼び出し結果を参照できます。ライブ表示と親セッションのタイミング再生には、Call 先の発言と記録された声も含まれます。音声を作り直す場合は各組織の現在の声設定を使うため、録音時と変わることがあります。親または子のタイミング記録がない場合は結合できず、画面に案内します。

Web の「参加人材」には、呼び出しが始まった組織の人材も追加され、秘書に戻った後も残ります。セッション再開時は呼び出し先の記録から復元します。読み上げをオンにすると声のクレジットも表示されます。

Web の「セッション」タブのレポートには、Call／Jump の移動先・ワークフロー・子セッションと結果をフロー図に表示し、結果の全文も掲載します。図の Call／Jump を選ぶと子セッションに切り替わり、「親に戻る」で元のレポートに戻れます。絞り込みで呼び出し先が隠れている場合は絞り込みを解除します。閲覧だけでは LLM を呼びません。

**制限:** 取消候補の記憶は同じ秘書セッションでのみ有効で、再開後には引き継がれません。`jump` 後の Web の組織選択欄は入口の秘書デスクのままですが、入力は移動先へ送られます。確認が必要なため無人バッチには対応しません。モデルが指定形式で回答できない場合は実行せず、エラーを表示します。

#### 実行例

```bash
# --- Phase 1: 1人 ---
python MultiRoleStudio.py --org solo                          # 対話
python MultiRoleStudio.py --org solo --topic "テスト" --stream off   # バッチ

# --- Phase 2: 3人（trio）---
python MultiRoleStudio.py --org trio                           # 直接送信（全員 serial）
python MultiRoleStudio.py --org trio --workflow discussion --topic "議題" --stream off
python MultiRoleStudio.py --org trio --workflow discussion_sourced --topic "議題" --stream off
python MultiRoleStudio.py --org trio --workflow quiz --topic "日本の首都は？" --stream off
#   quiz: 出題(serial) → 全員回答(parallel) → 採点(serial)

# --- Phase 3: 会議・開発（nokuru）---
python MultiRoleStudio.py --org nokuru --workflow meeting --topic "秋キャンプの行き先" --stream off
python MultiRoleStudio.py --org nokuru --workflow dev --topic "hello 関数" --stream off

# --- Phase 5h: 自己改善開発チーム（studio_dev）---
python MultiRoleStudio.py --org studio_dev --workflow meeting \
  --topic "次 Phase のスコープを design.md に沿って整理" --stream off
python MultiRoleStudio.py --org studio_dev --workflow dev \
  --topic "loader の E204 mock 対応を実装" \
  --files user_context/corpus/design_summary.md schemas/ --stream off
# §10.4: design.md 全文の毎回注入は非推奨（corpus 要約 + 必要時 --files が推奨）
# user_context: cp user_context/my_context.example.md user_context/my_context.md

# dev 終了後: セッション出力に表示される成果物ディレクトリで検証
#   例) 成果物: sandbox/session_20260713_180000
cd sandbox/session_<session_id>
./run_all.sh    # pytest と __main__ 付きスクリプトを順に実行（PYTHONPATH=. 済み）

# --- ニュース番組（broadcast_studio）+ VOICEVOX 読み上げ ---
# 詳細は「ニュース番組と読み上げ」節
python MultiRoleStudio.py --org broadcast_studio --workflow broadcast_news_show \
  --topic "今日の日本のニュースをお願いします" --web-search --voice

# --- Phase 5c: 成果物採用（作業ツリーへ反映 + Git 1コミット）---
python MultiRoleStudio.py --apply <session_id>
python MultiRoleStudio.py --apply <session_id> --apply-branch   # studio/<session_id> ブランチでコミット
# Web: セッションタブ → 「成果物採用」。dirty tree 時は中断（§7.6）

# --- テスト（API キー不要）---
python -m pytest tests/parity/ -v

# --- Phase 4: Web UI ---
python MultiRoleStudioWeb.py --org solo          # チャット + 設定編集 + ファイル添付（port 7862）
python MultiRoleStudioWeb.py --org trio --port 7863
python MultiRoleStudioWeb.py --org nokuru      # quiz / meeting デモ（hinata, satsuki, kaede）
python MultiRoleStudioWeb.py --org broadcast_studio --no-browser --host 0.0.0.0 \
  --voicevox-url http://192.168.1.20:50021   # サーバー用 PC（ブラウザは別 PC）
# 終了: コンソールで q + Enter（design.md §8.6）
# RAG（Phase 6）: studio_config で user_context.rag.enabled → Web「コンテキスト RAG」で index 再構築
```

#### 画像添付と画面撮影（Web）

添付欄から JPEG / PNG を選ぶと「画像の観察役」が表示されます。画像入力に対応するモデルを割り当てた参加者を選び、メッセージを送信してください。観察役だけが画像を受け取り、その説明が他の参加者にも共有されます。一部のテキスト専用モデルは候補から除外されますが、それ以外の画像対応状況は自動判定されないため、確認してください。候補がない場合は設定で画像対応モデルを割り当て、ページを再読込します。

クリップボードの JPEG / PNG は、メッセージ欄で Ctrl+V（macOS は Command+V）を押して添付できます。Windows では Win+Shift+S で撮影した後、「画像を貼り付け」ボタンでも添付できます。ボタンの下に読み取り状態やエラーが表示されます。ボタンでの読み取りには localhost または HTTPS と、ブラウザーの許可が必要な場合があります。使えない場合は Ctrl+V を使ってください。

Windows 以外の「画面を撮影」を押すと Web のウィンドウが隠れ、ドラッグした画面範囲が PNG として添付された後、ウィンドウが復帰します。Esc でキャンセルできます。ウィンドウ単位の選択ではありません。同一端末の localhost 接続と Wayland 環境、および `wlrctl`・`slurp`・`grim` が必要です。外部公開や `--share` では使用できません。

画像は1枚あたり 10 MiB・2000万画素以下です。観察結果はセッションログに保存されます。画像自体はセッションに保存されませんが、Gradio の一時キャッシュに残ります。外部サービスへ送信する場合は追加費用がかかり、観察呼び出しの費用は会議の集計に含まれません。

#### MultiRoleStudioCLI（ターミナル版 v0.4.0）

従来の `MultiRoleStudio.py` はそのまま残し、画面分割する対話版を別入口として用意しています。
会話・読み上げ中の文・回答待ち／音声合成／再生の状態・入力欄を表示し、端末のリサイズに追従します。
Python 標準の `curses` を使い、追加の TUI パッケージは不要です（Linux 向け）。

```bash
python MultiRoleStudioCLI.py --org solo
python MultiRoleStudioCLI.py --org nokuru --workflow meeting
# 音声合成は別 PC の VOICEVOX を利用できる
python MultiRoleStudioCLI.py --org solo --voicevox-url http://192.168.1.20:50021
# 日本語入力メソッドの状態行を使わない端末では最下行も利用
python MultiRoleStudioCLI.py --org solo --reserve-lines 0
```

- Enter で送信、`/quit` または Ctrl-Q で終了。読み上げと未再生の音声を中止し、次の処理に進まず終了します。実行中の LLM や音声合成の通信は強制キャンセルできず、送信済みのリクエストには費用が発生する場合があります。LLM の応答待ち中は終了まで待つことがあります。
- 通常の入力欄に主なコマンドを表示します。`/help` でコマンドとキー操作の一覧を表示し、LLM には送信しません。
- F5 または Ctrl-T で会話欄とライブタイムラインを切り替えます。実行中も切り替えられ、PgUp / PgDn や上下キーで表示行を移動できます。Web版と同じ順に LLM回答・ENGINE のホスト名またはIPアドレス・スピーカー再生を並べ、バーに収まる範囲で役割を省いた話者名を表示します。`#` は経過、`>` は進行中です。並列回答は完了後に所要時間から推定して表示され、進行中は表示されません。時刻は画面がイベントを受け取った時点の概算で、表示履歴はセッションごとに最大2000件です。
- ライブ・再生のタイムラインは F7 / F8 で縮小・拡大し、Ctrl-B / Ctrl-F で表示時間を前後に移動できます。拡大時は現在位置を自動追従し、過去を表示中は F11 または Ctrl-F で現在位置まで戻すと追従を再開します。画面幅に合わせた全体表示へは F7 で戻せます。
- タイムラインのバーはWeb版に合わせ、回答を青、合成を黄（オレンジの代替）、再生を赤で表示します。色に対応しない端末では文字だけで表示します。
- スピーカー再生は、同じ発言内の短い区切り（0.25秒以内）をつないで話者名を1回表示します。長い待ちは空白にし、別の発言は同じ話者でも別のバーにします。
- F6 または `/replay` で保存済みセッションを再生します。組織・ワークフローで絞り込み、セッションを選択します。回答処理中は開けず、待機中の読み上げが終わってから開きます。元の会話は変更しません。
- セッション選択画面で R を押すと、ユーザー入力を含む全発言の音声を現在の声・読み辞書で作り直して再生します。Web版と同じく、確認画面なしで既存音声を上書きします。
- セッション選択画面で C を押すと、Web版と共通の未承認の読み候補を確認できます。画面内の C で点検を手動実行し、Space で候補を選択、E で1件の読みを修正、A で本登録、D で却下します。点検は VOICEVOX と LLM を使用し、料金が発生する場合があります。点検中の Esc / Ctrl-Q は通信の終了を待ってから戻る／終了します。Web版と同じく、英字を含む候補は未承認でも読み上げに適用されます。
- 全音声の作り直し・不足音声の生成中は、Web版・ターミナル版とも ENGINE ごとの実際の合成状況をタイムラインに表示し、完了後は再生に切り替わります。表示は一時的なもので、セッションのタイムライン記録は変更しません。ターミナル版では生成中も F7 / F8、Ctrl-B / Ctrl-F、F11 と上下・PgUp / PgDn で表示を操作できます。
- 音声の作り直しでも通常の読み上げと共通の割り振りを使い、過去の合成実績と文の長さから予想完了時刻が早い ENGINE を選びます。同じ接続先には、その処理内で同時に複数の文を送らず、合成結果は元の文順に結合します。
- 再生方式は Web 版と同じ「連続」が既定で、無音の待ちを飛ばします。M キーで「連続」と、記録された時刻に沿って待つ「実時間」を切り換えられます。
- ライブ・保存セッション再生中は、読み上げ中の回答が画面内に見えるよう自動スクロールします。画面に収まらない回答は、音声の長さと文の区切りから読み進む位置を推定して追従します。手動でスクロールすると自動追従を止め、End で再開します。再生画面では Space で一時停止・再開、左右キーで前後の発言へ移動、F5 / Ctrl-T で会話とタイムラインを切替、Esc で元の会話に戻ります。前への移動は Web 版と同じく、現在の発言を2秒超聞いていればその先頭、それ以外は前の発言に戻ります。文に分割された回答も1つの発言として扱います。
- 再生は LLM を呼びません。通常再生では、ユーザー入力を含め不足する音声を Web 版と共通の処理で VOICEVOX を使って生成します（既存音声は上書きしません）。生成中に Esc / Ctrl-Q で中止できますが、送信済みの合成が終わるのを待ち、すでに完成した音声は残ります。生成できない場合は通知します。タイミング記録がない場合は会話ログ順と音声の長さから再生時刻を推定し、記録された時刻と会話の対応を復元できない場合は会話を一括表示します。音声再生にはローカルのプレーヤーが必要です。
- ライブ・再生とも、読み上げ中の回答本文をシアンで強調します。色が使えない場合は端末が対応する太字または反転を使います。
- F2・F3 または `/select` で組織とワークフローを選択し、新しいセッションへ切り替えます。上下キー・PgUp / PgDn（Ctrl-P / Ctrl-N も可）・Enter で選択、Esc で戻ります。直接送信も選択できます。現在の組織・ワークフローは会話見出しに表示します。
- 回答中に切り替えた場合は回答と読み上げの完了を待ちます。人間への確認があるときは回答してください。待機中は `/cancel-switch` で予約を取り消せます。過去の会話は画面に残りますが、新セッションの文脈には引き継がれません。検証エラー時は元のセッションを続けます。`--mapping` の指定は切り替え後も適用されます。
- `/call` で一覧から呼び出し先を選択、または `/call <組織ID> <ワークフローID>` で指定します（直接送信はワークフローに `-`）。引き継ぐ会話を「なし／直近のターン／全文」から選び、トピックを入力して内容を確認してから実行します。組織指示・ユーザーコンテキスト・RAG は設定に応じて別途付加されます。
- `/jump` または `/jump <組織ID> <ワークフローID>` は同じ手順で文脈を選び、現在のセッションを終了して移動先に置き換えます。`call → jump → return` では階層を増やさず元の親へ戻り、親に返すのは jump 先の会話だけです。移動元の情報は選択に応じて jump 先に渡りますが、jump 先の回答に反映される場合を除いて親には返りません。最上位での jump に戻り先はありません。セッション開始後、回答処理の完了を待って実行できます。
- 呼び出し先とは続けて会話でき、`/return` で回答・読み上げの終了後に元へ戻ります。子の会話全文は親の次の質問と一緒に渡されます。呼び出しは3段まで入れ子にでき、開始前のセッションや回答処理中は呼び出せません。呼び出し中の F2・F3 / `/select` は使えません。全文を渡す場合はモデルの入力上限や費用に注意してください。
- 呼び出し元と先、jump 元と先は別セッションです。戻り値は親のログに残りますが、次の質問を送る前に終了した場合、セッション再開で未送信の戻り値は自動復元されません。`/quit` は全階層を終了し、進行中の呼び出しは中断として記録します。
- PgUp / PgDn または Ctrl-P / Ctrl-N でページ移動、上下矢印で1行ずつ会話をスクロール。End で最新への追従を再開、Home で履歴の先頭へ。
- 左右矢印・Backspace・Delete で入力を編集。Ctrl-A / Ctrl-E で入力の先頭／末尾、Ctrl-U でカーソル前を削除。
- 読み上げを指定しなければ音声処理を起動せず、読み上げ欄も出しません。会話は最大約10万文字を表示し、保存ログは省略しません。
- 推奨サイズは80桁×20行以上。全角文字は2桁扱いです。入力メソッド用に最下部の1行を空けます（`--reserve-lines`）。
- UTF-8 のロケールと、実際の端末に合った `TERM` / terminfo を使用してください。表示が乱れた場合は Ctrl-L で再描画できます。
- 会話・読み上げ・入力の見出しは基本色のシアン＋太字で強調します。話者名（あなたを含む）は初出順に6色（黄・緑・マゼンタ・青・赤・白）＋太字で色分けします（v0.2.0）。計測・通知などの進行用ラベルは色を付けません。色非対応端末では見出しが太字のみ、話者名は通常表示になります。
- Raspberry Pi Zero 2 W と fbterm + uim-fep の実機では未検証です。変換中の描画・候補表示・キーの競合を確認してください。

初版は会話と読み上げ状況の表示に限定しています。Web の設定編集やセッション再開、従来 CLI のバッチ処理は追加していません。

##### Raspberry Pi などでのインストール

`requirements.txt` には Web・テスト・複数プロバイダーの依存も含まれます。メモリーの少ない環境で、ターミナル版と Groq だけを試す場合は、既存の環境とは別の仮想環境で次を実行できます。

```bash
python3 -m venv ~/multirole-cli-venv
source ~/multirole-cli-venv/bin/activate
python -m pip install --no-cache-dir --only-binary=:all: \
  "langchain-core>=0.3.75,<1.0" "jsonschema>=4.23" "langchain-groq>=0.3.8,<0.4"
python -m pip check
```

`--only-binary=:all:` はソースからのビルドを避ける指定です。Python・OS・CPU に対応する配布物がない場合はインストールに失敗します。別のプロバイダーを使う場合は、そのプロバイダー用パッケージも必要です。
Pi Zero 2 W の Python 3.11 では Groq を使った solo の回答を確認した例がありますが、すべての構成の動作を保証するものではありません。

`pip check` で `No broken requirements found.` と出れば、インストール済みパッケージの依存関係に矛盾はありません。例えば、古い `langchain 0.3.10` と `langsmith` のバージョン不一致が出た場合は、このリポジトリ指定のバージョンに更新し、再確認します。

```bash
python -m pip install --no-cache-dir --only-binary=:all: "langchain==0.3.27"
python -m pip check
```

別のエラーが出る場合は、その内容を確認してください。`pip check` の成功だけでは、インストール中のすべてのエラーや実行時の動作は確認できません。

**クイズ（Web UI）サンプル入力** — 組織 `nokuru`、ワークフロー `quiz`（詳細は design.md §6.7）:

| 段階 | 例 |
|---|---|
| 初回 | `日本で2番目に面積の大きい都道府県は？` |
| 割り込みを誘発 | `光の三原色は何？ 出題前に回答形式を確認して` |
| 割り込み返答 | `選択肢4択でお願い` |
| 割り込みなし | `月面着陸の年は？ 自由記述でそのまま出題して` |

`quiz` は `interrupt_on` ありのため Web UI / 対話モードで試す（`--topic` バッチ不可）。

`dev` ワークフローは implementer → reviewer → judge のループでコードを改善し、
終了時に `studio/artifacts.py` がコードブロックを `sandbox/session_<id>/` へ抽出する。
レビュー・judge ステップの例示コードは成果物に含めない（誤抽出防止）。

`discussion_sourced` は participant → source_checker を最大3反復し、
確認不要時は source_checker が `【確認完了】` でループを終了する。
「ソースは？」への有効な回答は URL・正式資料名、または事実主張の取り下げ（仮説への格下げ）のみ。
「要確認・再調査予定」だけでは完了扱いにしない。

| オプション | 説明 |
|---|---|
| `--org` | 組織 ID（`solo`, `trio` 等） |
| `--workflow` | 省略時は**直接送信**。`discussion` / `discussion_sourced` / `quiz` / `meeting` / `dev` |
| `--topic` | 指定時は**バッチ**（1 発完走）。省略時は対話（`q` で終了） |
| `--apply` | sandbox 成果物を作業ツリーへ適用し Git コミット（§7.6） |
| `--apply-branch` | `--apply` 時に `studio/<session_id>` ブランチを作成 |
| `--no-user-context` | ユーザーコンテキストを注入しない（付録D） |
| `--no-user-context-rag` | RAG のみ注入しない（付録D.10。`my_context` は維持） |
| `--user-context-reindex` | `user_context/corpus/` から index 再構築 |
| `--stream off` | ストリーミング OFF（推奨: 速度比較・ログ確認） |
| `--web-search` | ウェブ検索を有効にする。`model_mapping` で `"web_search": true` の人材のみ。対応: Groq / OpenAI / xAI / Anthropic / Gemini。SakuraAI など非対応のプロバイダはツールを付けず、文脈だけで続ける |
| `--voice` | VOICEVOX で発言を読み上げ、`sessions/audio/<session_id>/` に wav を保存 |
| `--voicevox-url` | VOICEVOX の接続先（URL または `voicevox_engines.json` の登録名）。未指定なら `voicevox_engines.json` の有効な ENGINE、なければ環境変数 `VOICEVOX_URL`、それも無ければ `http://127.0.0.1:50021`。カンマ区切りで複数指定すると並列合成 |
| `--benchmark` | 問題セット（JSON / JSONL）を組織の全モデルに流し、自動採点・集計する（下の「クイズ・ベンチマーク」） |

各 step 終了時に `[assistant/model] | 秒 | in=… out=… (api/estimate) | tok/s | $…` を表示する。

- **in** … 入力トークン数（システムプロンプト・議題・指示・`--- 前の発言 ---`・履歴など、モデルへ送った全文）
- **out** … 出力トークン数（その step の応答テキスト）
- **(api)** … プロバイダー API が返した実数。**(estimate)** … API 非対応時の文字数概算
- **$** … `model_costs.csv` に基づく推定コスト（USD）

セッション終了時はモデル別集計を **Markdown 表**で表示（この部分のみ Markdown。他はプレーンテキスト）。
集計の正本は `sessions/<id>.jsonl` の `session_end.by_model`（JSON）に保存される。

**model_mapping:** 実行時に読む正本は `organizations/<org>/model_mapping.json`（`.gitignore`）。
`assistant` は `ai_assistants_config.json` のキー、`model` はその JSON 内の文字列。
`ai_assistants_config.json` の各プロバイダーには、任意で `model_param`（モデル名を渡す引数名。既定 `model`）、`system_param`（システムプロンプトを渡す引数名。無ければメッセージ）、`base_url`（https の接続先）、`api_key_env`（API キーを読む環境変数名）を書ける（例: Opper は `model_name` / `instructions`、さくらの AI Engine は `ChatOpenAI` + `base_url` + `SAKURA_AI_API_KEY`）。これらはサーバー側の設定だけから読み、アップロードファイルからは受け付けない（API キーを別のサーバーへ送られないようにするため）。さくらの AI Engine のアカウントトークンは `<UUID>:<シークレット>` の形式で、この文字列全体を環境変数に入れる。

**ウェブ検索の三段:** セッションのチェック（または `--web-search`）と、人材の `model_mapping.web_search: true` と、プロバイダの対応が揃ったときだけツールを付ける。さくらの AI Engine（`SakuraAI`）はホスト型ウェブ検索がなく、`ai_assistants_config.json` で `"web_search": false` にしてある。チャットでチェックを入れても検索は走らず、渡した文脈（RAG / 添付）だけで答える。今日のニュースが必要なら ChatGPT / Gemini / Anthropic / Groq など対応プロバイダへ切り替える。将来さくら側に検索が付いたら、同じエントリの `web_search` を `true` にし、必要なら `web_search_tool` にツール定義を足す。

**さくらの無料枠:** Chat Completions はアカウント全体で月 3,000 リクエスト（`model_costs.csv` の注記。数値は要確認）。Studio は `ai_assistants_config.json` の `quota`（`limit` 3000、`reserve` 80、`max_session` 2）と、今月のセッションログの step 数で案内する。新商品開発会議のような多人数ワークフローを SakuraAI にすると、清書用の残りを守り切れないので **API は呼ばず止める**。検証の打ち合わせは他プロバイダ、SakuraAI はソロの短い検証と清書に使う。他ツールやコントロールパネルからの利用はこの集計に入らない。
`.example` / `.providers.example` をコピーして編集する。CSV の `model` 列は**手動で写すときの参照用**（実行時には読まない）。

#### クイズ・ベンチマーク（`--benchmark`）

同じ問題セットを、組織の全モデル（`model_mapping.json` の割当）に同条件で流し、正解率・速度・コストを自動で集計する。人格は付けず、共通の簡素な指示を使う（`--style answer` で答えだけ、`--style reason` で簡潔な理由つき）。

```bash
python MultiRoleStudio.py --org quiz_evaluation --benchmark samples/benchmark/questions.example.json --trials 3
```

- **問題セット**: JSON（配列または `{"questions": [...]}`）または JSONL。置き場所は自由で、`--benchmark` にパスを渡す（自分用は `benchmark_questions/` に置くと `.gitignore` される。同梱例: `benchmark_questions/*.example.json` は追跡）。各問は `id`（省略時は通し番号）、`question`、`choices`（`{"A": "…"}`、省略可）、`answer`（省略すると採点しない）。例: [samples/benchmark/questions.example.json](samples/benchmark/questions.example.json)。
- **採点**: 回答の最終行『答え: ○』を読む（選択肢がある問題は記号、ない問題は文字列の一致）。取れない回答は誤答扱い。
- **安定性**: `--trials` で回数を増やすと、速度は平均より外れ値に強い中央値と p95 で見られる。失敗した呼び出しは `--retries` 回まで再試行し、それでも失敗したものはエラーとして記録（正解率の分母に入れない）。`--per-provider` でプロバイダーごとの同時数を抑えると、レート制限を避けやすい。`--rpm N` でモデルごとの 1 分あたりの呼び出し数を上限できる（例: Gemini Tier 1 の 25 回/分なら `--rpm 20`）。それでも 429 が出たときは、サーバーが示す秒数だけ同じモデルを止めて再試行し、待ち時間は応答時間に含めない（ライブラリ内部の再試行を無効化する。対応しないクライアントでは内部の再試行が残るので、コンソールに `Retrying ...` が出たら速度を高めに見ておく）。待った回数はレポートに記録する。
- **temperature**: 既定は 0（正解率と再現性を見るため固定）。`--temperature default` でプロバイダー既定値にできる。温度を受け付けないモデルは自動で既定値になるため、レポートの条件に「既定値で実行したモデル」を記録し、`results.csv` の `temperature` 列に実際の値を残す。
- **出力**: `benchmark_results/<日時>/` に `summary.md`（実行条件〔問題セットのパスと内容の hash、試行、指示、temperature、同時数、実行コマンド〕・タレントとプロバイダー・モデルの対応表・順位表・問題別の正解数・誤答した問題・使用した問題の一覧。表は「プロバイダー (モデル)」で表示し、タレント名は対応表だけに出す。記事にそのまま貼れる）、`results.csv`（試行ごと、Excel で開ける）、`summary.csv`（モデル別）、`raw.jsonl`（回答全文つき）を保存し、記事に貼れる Markdown の順位表と、誤答のあった問題を画面に表示する。順位は正解率優先、同率は中央値の短い順。
- 問題集は著作権に注意する（結果フォルダ `benchmark_results/` は `.gitignore`）。
- **Web UI**: `python MultiRoleStudioWeb.py` の「🎯 LLMベンチマーク」タブで、同じことができる。組織と対象モデルを選び、問題セット（JSON / JSONL）をアップロード（または `benchmark_questions/` から選択）し、試行回数・指示・temperature・呼び出し上限・同時数を指定して実行する。実行前に API 呼び出し回数の見積もりを表示し、実行中は進捗と「中断」ボタン、終わったら順位表などを画面に出して結果ファイル（`summary.md` あり）をダウンロードできる。過去の結果も一覧から開ける。中断したときは、そこまでの結果を保存する。

#### ニュース番組と読み上げ（VOICEVOX）

組織 `broadcast_studio`（ワークフロー `broadcast_news_show`）は、ディレクターが進行表を作り、メイン・サブ・コメンテーター・天気・スポーツの順に放送し、最後にディレクターが事実を点検する。

出演者には聞き手向けの本文だけを話し、本文の前後に内部向けの点検メモを付けないよう指示している。重要な未確認事項は本文中で伝える。モデルによっては指示どおりにならない場合がある。

番組の後に質問を続ける場合は、最初から `broadcast_news_follow_up`（ニュース番組と深掘りチャット）を選ぶ。初回は `broadcast_news_digest` と同じニュース3件を放送し、その後は入力した質問にコメンテーターが放送内容を踏まえて答える。セッションを再開・分岐した場合も引き継ぐ。別ワークフローからの切り替えでは前の会話は引き継がれない。

検索が必要な質問では、ウェブ検索をオンにし、コメンテーターに検索対応プロバイダーと `web_search: true` を設定する。追加検索はモデルの判断によるため、必要時のみ行うよう指示しているが保証はできない。検索できない場合や根拠が足りない場合は未確認として扱う。ニュースの正確さは元の報道も確認する。
ウェブ検索と VOICEVOX による読み上げに対応する。

**準備**

1. `organizations/broadcast_studio/model_mapping.example.json`（実 LLM の設定例）をコピーして `model_mapping.json` を作り、利用できる `assistant` / `model` に変更する。検索する人材には `"web_search": true` を付け、**検索対応のプロバイダ**（ChatGPT / Gemini / Anthropic / Groq 等。`SakuraAI` は不可）を割り当てる。検索には起動時のウェブ検索の有効化も必要。各プロバイダーの API キーが必要で、実行時に費用が発生する場合がある。API なしの試行には各人材を `{"assistant": "mock"}` にする。
2. [VOICEVOX](https://voicevox.hiroshiba.jp/) を起動しておく（アプリ版でも ENGINE 単体でもよい。既定は `http://127.0.0.1:50021`）。
3. 人材の既定の声は `talents/<id>.json` の `voice` に書く（`{"engine": "voicevox", "speaker": 14, "label": "冥鳴ひまり"}`）。組織だけ変えたいときや、`when_action` など組織固有の設定は、`voice_mapping.example.json` をコピーして `organizations/broadcast_studio/voice_mapping.json` を作る。

```json
{ "akari": { "label": "冥鳴ひまり", "speaker": 14, "speed": 1.0 } }
```

- 声は次の順に重ねる（後ろが優先）: **人材の既定の声**（`talents/<id>.json` の `voice`）→ **組織の上書き**（`voice_mapping.json` の人材ごとの項目）→ **役割の話し方**（`_roles`）→ **特定の発言**（`variants`）。人材に既定の声があれば、組織のファイルが無くても読み上げる。組織で読ませたくない人材は `"read": false` にする。常に音なしにしたい人材は `"voice": {"engine": "none"}` にする。「参加人材」には、読み上げをオンにしたとき、`エンジン名: キャラ名`、`音なし`、`音なし（この組織で停止）`、`声なし（読み上げません）` のいずれかを出し、声のない人材は通知もする。
- `_roles` は任意。`{"_roles": {"moderator": {"speed": 0.95, "pitch": -0.02}}}` のように、ワークフローの役割（スロット）名ごとに `speed` / `pitch` / `intonation` を変える。その役割で話す人材すべてに効く（声は変わらない）。直接送信（ワークフローなし）では効かない。記録には合った `slot` を残す。

- `speaker` は VOICEVOX の話者（スタイル）ID。一覧は `http://127.0.0.1:50021/speakers` で確認できる。
- `speed` / `pitch` / `intonation` は任意（話速・高さ・抑揚）。`label` は人間用のメモで、読み込みには使わない。
- マッピングのない人材は読み上げない。
- `when_action` は任意。指定すると、その文字列を `action` に含む step だけを読み上げる。ディレクターは進行表（放送前）と点検（放送後）の 2 回発言するため、`"when_action": "放送後"` で点検だけを読ませる（`.example` の設定）。この step は「ディレクター点検」以降も含めて全文を読む。
- `variants` は任意。`[{"when_action": "判定", "speed": 1.3, "speaker": 13}]` のように、`action` に文字列を含む step でだけ、基本の声に重ねて `speaker` / `speed` / `pitch` / `intonation` / `label` を切り替える（上から順に、最初に合うもの）。記録（`timeline.jsonl`）には合った `variant` を残すので、「音声を作り直して再生」でも同じ声になる。クレジットには基本と variants のキャラ名がすべて入る。
- Web UI の「⚙️ 設定編集」→「🔊 声」で、人材の既定の声・組織ごとの設定・役割の話し方を、人材 1 人ずつ編集できる。声は ENGINE の `/speakers` から選び（キャラ・スタイル）、速さ・高さ・抑揚、特定の発言（variants）を設定し、試聴してから保存する。一覧は実際に使う声と、その出どころ（人材の既定 / 組織の上書き）を示し、組織内で同じ声の人材がいると警告する。
- 人材名と声のキャラ名は合わせる必要がない。
- `voice_mapping.json` は環境依存のため `.gitignore` 対象。コミットするのは `.example`。
- 読みを直したい語は `voice_dictionary.json` に `"表記": "カタカナの読み"` で追加する（例: `"株探": "カブタン"`）。読み上げの直前に置換するだけで、画面とログの本文は変わらない。
  - ルート直下は全組織共通、`organizations/<org>/voice_dictionary.json` は組織専用。同じ表記は組織側が優先される。
  - 表記の空白は有無どちらも一致し、英数字と日本語の境目も空白を問わない（`H II領域` で `HII領域` や `H II 領域` も一致。数字どうしの間は厳密）。空白が入りうる語は、空白入りで書く（空白なしで書いた表記は、空白入りの本文に一致しない）。正規表現を使いたいときは、表記を `re:` で始める（例: `"re:(\\d+)分": "\\1フン"`）。不正な式や空文字に一致する式は警告して無視する。
- 出典の引用記号（`【1†L79-L84】` 等）は読み上げ時に誤読されるため、`broadcast_studio` / `solo` の `common_directives` で「報道機関名を文章で言う」よう指示している。
- 発言末尾の「（進行メモ）…」「ディレクター点検」以降、Markdown 記号、URL、検索結果の参照記号（例: `【1†L16-L24】`）は読み上げない。参照記号は画面とセッションログには残る。

**CLI**

```bash
python MultiRoleStudio.py --org broadcast_studio --workflow broadcast_news_show \
  --topic "今日の東京株式市場の動きについて解説してください。" --web-search --voice
```

- `--workflow broadcast_news_show` が必要（省略すると全員が順に話す直接送信になる）。
- 全員の発言を生成してから読み上げが始まり、再生が終わるまでコマンドは終了しない。
- VOICEVOX に接続できない場合は警告を出して読み上げなしで続行する。
- 生成した wav は `sessions/audio/<session_id>/NN_<talent_id>.wav` に残る。

**Web UI（ブラウザで再生）**

```bash
python MultiRoleStudioWeb.py --org broadcast_studio
```

左の「ウェブ検索」「読み上げ」にチェックを入れて送信する。発言ごとの音声が、読み上げプレイヤーで順に自動再生される。
ブラウザの自動再生制限で音が出ない場合は、プレイヤーを一度手動で再生する。
セッションタブの「タイミング再生」では、あとから聞き返すときにユーザーの入力も回答の前に読み上げる（ライブ中は読まない）。声は `voice_mapping.json` の `user`（無ければ春日部つむぎ）。古い記録は対応を推定できる場合に順序を補い、推定した箇所や復元できない場合は画面に表示する。CLI のスピーカー再生は再生処理の時刻であり、実際に音が出た時刻とは限らない。

**3 台構成（Studio サーバー / VOICEVOX サーバー / ブラウザ）**

```bash
# Studio サーバー
python MultiRoleStudioWeb.py --org broadcast_studio --no-browser --host 0.0.0.0 \
  --voicevox-url http://<VOICEVOX の PC>:50021
# ブラウザ: http://<Studio サーバーの PC>:7862
```

PowerShell では行継続に `` ` `` を使うか、1 行で書く（`\` は使えない）。

```powershell
python MultiRoleStudioWeb.py --org broadcast_studio --no-browser --host 0.0.0.0 `
  --voicevox-url http://<VOICEVOX の PC>:50021
```

**VOICEVOX ENGINE の起動（VOICEVOX サーバー側）**

```powershell
# Windows 配布版（CPU 版）。既定は 127.0.0.1:50021 のため、別 PC から使うなら --host が必須
.\run.exe --host 0.0.0.0
# スレッド数を指定する場合（未指定なら自動。同じ PC で LLM 等も動かすなら絞る）
.\run.exe --host 0.0.0.0 --cpu_num_threads 4
```

```bash
# Docker（CPU 版）。127.0.0.1: を付けると外部から接続できない
docker run --rm -p 50021:50021 voicevox/voicevox_engine:cpu-latest
```

```powershell
# Windows ファイアウォールの許可（管理者権限の PowerShell。RemoteAddress は自分の LAN に合わせる）
New-NetFirewallRule -DisplayName "VOICEVOX 50021" -Direction Inbound -Protocol TCP -LocalPort 50021 -Action Allow -RemoteAddress 192.168.0.0/24
```

```bash
# Studio サーバー側の PC から疎通確認
curl http://<VOICEVOX の PC>:50021/version
```

- 既定ポートは `50021`。変える場合は `--port` を指定し、ファイアウォールと `--voicevox-url` も合わせる。
- オプションは ENGINE のバージョンで変わることがある。`run.exe --help` で確認する。
- VOICEVOX 側は、外部からの接続を受ける設定（`--host 0.0.0.0`）で起動する。
- **VOICEVOX / Web UI とも認証がない。** 信頼できる LAN 内でのみ使い、インターネットには公開しない（`--share` も使わない）。
- 合成は Studio サーバーが VOICEVOX に依頼し、できた音声をブラウザへ渡す。ブラウザから VOICEVOX へは直接つながない。
- `--voicevox-url` にカンマ区切りで複数の ENGINE を指定すると、発言内の文を空いている ENGINE に振り分けて並列合成する（例: `--voicevox-url http://pc1:50021,http://pc2:50021`）。接続できない ENGINE は外して続行する。全 ENGINE を同じ VOICEVOX バージョンに揃えること（speaker ID が違うと声が変わる）。
- ENGINE に名前を付けて管理するには、ルートに `voicevox_engines.json`（個人設定のため git 管理外。書き方は `voicevox_engines.example.json`）を置く。`name`・`url` が必須で、`device`（cpu/gpu）、`parallel`、`enabled`、`note` は任意。`--voicevox-url` を省くと有効な ENGINE を全部使い、`--voicevox-url pc1,pc2` のように名前でも指定できる。タイミング再生用の記録（`timeline.jsonl`）の合成記録に `engine_name` が入るので、IP が替わっても同じ ENGINE として集計できる。URL にホスト名（`pc.local` など）を使うと、IPv4 に引いてから接続する（IPv6 を先に試す数秒の遅れを避ける）。
- ENGINE の速さは `python util/voicevox_bench.py`（`--engine` で絞り込み、`--trials` で回数）で測れる。短・中・長の文を逐次と同時 2〜3 並列で合成し、初回と 2 回目以降、ENGINE の version とデバイスを `benchmark_results/voice_<日時>/` の `samples.csv` と `report.md` に出力する。
- Web UI の「🔊 VOICEVOX」タブでも、ENGINE の一覧と状態、有効/無効の切り替え（`--voicevox-url` を指定せず設定ファイルを使う場合、進行中の合成はそのまま完了し、次の合成から反映）、同じベンチマーク（進捗タイムライン・中断付き。読み上げ中は実行不可）、過去セッションからの速さの集計を使える。`former_urls` を書くと、IP が替わった ENGINE の過去の記録を現在の名前に合算する。
- Web の「タイミング再生」や TUI の保存セッション再生では、読み上げを使わなかった会話も、現在の声設定と接続できる ENGINE で音声を作れる。実際の読み上げ時刻は記録されていないため、会話順と生成音声の長さから再生時刻を推定する。役割が記録されていない場合は役割別の声設定を再現できない。
- 音声再生成の実績は `sessions/audio/<セッションID>/regeneration/` に実行ごとの JSONL で保存する。文の本文は記録せず、ENGINE・文字数・開始時刻・合成時間・成功／失敗を残す。中止時も完了した合成の記録は残り、保存エラーは通知する。VOICEVOX タブの「過去セッションの速さ」は通常の読み上げと再生成を合わせ、合成記録が最近更新されたセッションから集計する。「うち再生成」は成功件数で、失敗は中央値に含めない。既存の再生用タイムラインは変更しない。
- 通常読み上げと再生成の割り振りには、最近30セッションの通常・再生成実績の1文字あたり合成時間の中央値を使う。実績のない ENGINE は既知の中央値で見積もり、全 ENGINE の実績がない場合は従来どおり空いた順に使う。再生成では長い文から合成するが、音声は元の順に結合する。予測値のため、負荷や文の内容によって実際の時間短縮は保証されない。

| Web 起動オプション | 説明 |
|---|---|
| `--org` | 初期の組織 ID |
| `--workflow` | 起動時に選択するワークフロー ID。省略時は組織の `default_workflow`、なければ直接送信。その組織で使えないときは警告して `default_workflow` で起動する |
| `--port` | ポート番号（既定 7862） |
| `--no-browser` | 起動時にブラウザを開かない |
| `--host` | 待ち受けアドレス。既定は自分の PC のみ。別 PC から開くなら `0.0.0.0` |
| `--voicevox-url` | VOICEVOX の接続先 |
| `--share` | Gradio 公開トンネル（認証なしのため非推奨） |

**注意**

- VOICEVOX の音声は、キャラごとに利用規約とクレジット表記のルールがある。配信・公開する場合は確認する。
- CPU 合成は遅いことがある（Core i7 2600K で数十秒〜）。発言を長くしすぎない。

#### 時事解説チャンネル風（broadcast_studio / `broadcast_topic_show`）

こちらが入れたお題について、**事実 → 背景・深掘り → 予想・推測**の順に話す運用。`broadcast_news_show` と違い、天気・スポーツは扱わない。

| 役割 | 人材 ID | 内容 |
|---|---|---|
| ディレクター | `midori`（みどり） | 放送前にお題を調べてリサーチメモを作り、放送後に点検する |
| 司会 | `akari`（あかり） | 導入、パートの合間のつなぎ、締め |
| 事実担当 | `souta`（そうた） | 起きたことを事実だけで伝える |
| 解説者 | `gou`（ごう） | 背景、深掘り、用語のかみ砕き |
| 予想担当 | `yuuma`（ゆうま） | 見通し、2 つのシナリオ、確度と根拠 |

人材 ID は人物名で、役割名・組織名を含めない。役割は `workflow_bindings`（スロットへの割当）と組織の `role_directives`（キーはスロット名）で与える。

- 人材を入れ替えるときは、`organizations/broadcast_studio/config.json` の `workflow_bindings` を変える。役割の指示は新しい人材に自動でついていく。
- `model_mapping.json` は人材 ID で紐づいているため、新しい人材の分を足す。声は、人材の `voice`（既定）に書くか、組織の `voice_mapping.json` に足す。
- 注意事項（同じキーの適用、複数スロット、直接送信など）は、[設計書 §3.3](docs/MultiRoleStudio/design.md) の「role_directives の使い方と注意事項」を参照。

```bash
# model_mapping.json は .gitignore。初回は .example をコピーして編集
cp organizations/broadcast_studio/model_mapping.example.json organizations/broadcast_studio/model_mapping.json

python MultiRoleStudio.py --org broadcast_studio --workflow broadcast_topic_show \
  --topic "食料品の消費税減税法案について" --web-search --voice

python MultiRoleStudioWeb.py --org broadcast_studio --workflow broadcast_topic_show   # Web では入力欄にお題を入れる
```

- `--workflow broadcast_topic_show` が必要（省略すると全員が順に話す直接送信になる）。
- 読み上げは、人材の既定の声（`talents/*.json` の `voice`）で読み上げる。組織だけ変えるときは `voice_mapping.example.json` をコピーして `voice_mapping.json` を作る。ディレクターは `when_action` を使い、放送後の点検だけを読み上げる。
- 予想は「予想では」「と見られます」と言い分け、事実と同じ文に混ぜない（`common_directives`）。点検でも、予想を事実のように言った箇所を指摘する。

#### 主要ファイル

| パス | 内容 |
|------|------|
| `MultiRoleStudio.py` | CLI 入口 |
| `MultiRoleStudioWeb.py` | Web 入口（Phase 4a〜4e） |
| `studio/assistant_availability.py` | API キー未設定 assistant の判定（§8.3 #10） |
| `studio/mapping_form.py` | model_mapping フォーム用データ変換 |
| `studio/session_report.py` | セッション一覧・Markdown レポート生成（§8.5） |
| `studio/sessions_ui.py` | セッションタブ UI |
| `studio/web_ui.py` | エンジンイベント → Gradio 表示、組織別 workflow 選択肢 |
| `studio/voice.py` | VOICEVOX 読み上げ（合成・保存・ブラウザ再生キュー・読み辞書） |
| `studio/voice_engines.py` | VOICEVOX ENGINE の登録名（`voicevox_engines.json`）と、ホスト名の IPv4 解決 |
| `studio/voice_bench.py` | VOICEVOX ENGINE の速さの測定（`util/voicevox_bench.py` から使う） |
| `studio/voice_stats.py` | 過去セッションの合成記録（`timeline.jsonl`）から、ENGINE ごとの速さを集計 |
| `studio/voice_ui.py` | VOICEVOX タブ UI（ENGINE 一覧・有効/無効・ベンチマーク・速さの集計） |
| `studio/voice_mapping.py` | 声の設定（人材の既定・`voice_mapping.json`・`_roles`）の読み書き・検証・話者一覧・試聴 |
| `studio/voice_mapping_ui.py` | 設定編集の「🔊 声」サブタブ UI |
| `studio/benchmark.py` | クイズ・ベンチマーク（問題セット・並列実行・自動採点・集計） |
| `studio/benchmark_ui.py` | ベンチマークタブ UI（問題セット選択・実行・結果表示） |
| `studio/config_store.py` | 設定の保存・削除・バリデーション |
| `studio/settings_ui.py` | 設定編集タブ UI |
| `studio/` | loader / engine / bindings / logging / artifacts |
| `workflows/` | `discussion.json`, `discussion_sourced.json`, `quiz.json`, `meeting.json`, `dev.json` |
| `samples/` | 固定デモ用 jsonl / 議事録（§10.5） |
| `talents/*.json` | 人材定義（`hinata`, `satsuki`, `kaede` 等） |
| `sandbox/session_<id>/` | dev 成果物と `run_all.sh`（**.gitignore**） |
| `organizations/<org>/config.json` | 編成・バインディング |
| `organizations/<org>/model_mapping.json` | assistant + model（**.gitignore**） |

## 📚 ドキュメント

### MultiRoleStudio
- 📐 **[設計書](docs/MultiRoleStudio/design.md)** — 仕様・Phase ロードマップ・データ構造（正本）
- 🎬 **[デモの実行と録画](docs/MultiRoleStudio/demo.md)** — `demo/make_demo.py` の使い方・シーン・注意点

### コスト・コード保存
- 💰 **[コスト管理](docs/cost-management.md)** - 統合コスト管理とプロバイダーマッピング
- 💾 **[sandbox 保存](docs/sandbox-saving.md)** - AI 生成コードの抽出・保存、run_all.sh、成果物の採用

### MyPedia
- 🌐 **[MyPedia ガイド](docs/mypedia/README.md)** - Web Q&A の起動方法・引数・API仕様

## 🔧 統合管理ユーティリティ

### 1. モデルコスト管理（SQLite） - `model_costs_db.py`

**NEW!** `model_costs.csv`をSQLiteデータベースとして管理し、高度な分析が可能：

```bash
# データベースにロード
python model_costs_db.py load

# 最安値モデルを検索
python model_costs_db.py cheapest --limit 5

# プロバイダー別比較
python model_costs_db.py provider OpenAI

# 2つのCSVファイルを比較
python model_costs_db.py compare-files model_costs.csv model_costs_backup.csv

# 価格変動を分析
python model_costs_db.py price-changes

# SQLクエリを実行
python model_costs_db.py sql "SELECT * FROM model_costs WHERE provider='OpenAI'"

# インタラクティブSQLモード
python model_costs_db.py sql-interactive

# グラフ生成（matplotlibが必要）
python model_costs_db.py price-changes --graph
```

**SQLクエリ集（`sql/`フォルダ）:**
- `01_check_dates.sql` - 日付確認
- `02_cheapest_models.sql` - 最安値モデル
- `03_provider_comparison.sql` - プロバイダー比較
- `04_price_changes.sql` - 価格変動分析
- `05_groq_models.sql` - Groqモデル一覧
- `06_new_models.sql` - 新規追加モデル
- 他多数...

### 2. 組織設定バリデーション - `validate_org_configs.py`

組織設定ファイルのモデル名を`model_costs.csv`と照合し、自動修正：

```bash
# 全組織の設定を検証
python validate_org_configs.py validate

# 自動修正（同じタイプのモデルに置換）
python validate_org_configs.py fix

# 即座に修正を適用
python validate_org_configs.py fix-force
```

**機能:**
- ✅ モデル名の存在確認
- ✅ 同じタイプのモデルへの自動置換（Opus→Opus、70B→70B）
- ✅ バックアップ自動作成
- ✅ 詳細レポート出力

### 3. AI設定とコスト管理 - `update_ai_config.py`

AI設定とコスト管理を一元的に行うツール：

```bash
# AI設定の更新（最新モデル情報を取得）
python update_ai_config.py

# コスト一覧の表示
python update_ai_config.py costs list

# AI設定とコスト情報の整合性確認
python update_ai_config.py costs verify

# モデルコスト情報の追加（単価は 1K トークンあたり。公式の 100 万トークンあたりの価格は 1000 で割る）
python update_ai_config.py costs add gpt-5 OpenAI 0.00125 0.01 "Latest GPT-5 pricing"
```

詳細は [コスト管理ドキュメント](docs/cost-management.md) を参照してください。

## 🚀 クイックスタート

### 必要な準備

```bash
pip install langchain-openai langchain-anthropic langchain-google-genai langchain-groq langchain-together langchain-mistralai opperai
```

### 環境設定

**⚠️ 重要: APIキーの設定**

使用するプロバイダーに応じて環境変数を設定してください：

```bash
set OPENAI_API_KEY=your_openai_key
set ANTHROPIC_API_KEY=your_anthropic_key
set GOOGLE_API_KEY=your_google_key
set GROQ_API_KEY=your_groq_key
set TOGETHER_API_KEY=your_together_key
set MISTRAL_API_KEY=your_mistral_key
set OPPER_API_KEY=your_opper_key
```

**📝 注意事項:**
- 使用するAIモデルに対応するAPIキーの設定が必要です
- APIキーが設定されていない場合、認証エラーが発生します
- 少なくとも1つのAPIキー（推奨：GROQ_API_KEY）を設定してください

### 旧版（Chat / MultiRoleChat）

廃止しました。必要な場合は `git checkout legacy-ui-pre-migration` で取り出せます。日常利用は MultiRoleStudio です。

## 🔧 設定ファイル構造

```
llm-chat-system/
├── MultiRoleStudio.py                 # MultiRoleStudio CLI（現行）
├── studio/                            # エンジン本体
├── schemas/                           # JSON Schema（定義の正本）
├── talents/                           # 人材プール（MultiRoleStudio）
├── organizations/
│   ├── solo/                          # Phase 1 最小組織（config + model_mapping.example）
│   ├── creative_org/                  # 創造性特化組織
│   │   └── config.json               # 組織設定とワークフロー
│   ├── quiz_evaluation/              # クイズ評価組織
│   │   ├── config.json               # 8つのAIプロバイダー設定
│   │   └── README.md                 # 性能評価結果・使用方法
│   ├── groq_fast_discussion/          # Groq専用高速議論・ディベート組織
│   │   └── config.json               # 3ワークフロー: quick_discussion/debate/issue_discussion
│   ├── nokuru/                        # Phase 3 サンプル（meeting / dev、hinata・さつき・かえで）
│   ├── studio_dev/                    # Phase 5h メタサンプル（自己改善開発チーム）
│   │   ├── config.json               # workflow_bindings、role_directives
│   │   └── model_mapping.example.json
│   ├── tech_startup/config.json      # テックスタートアップ組織
│   ├── consulting_firm/config.json   # コンサルティング組織
│   └── default_company/config.json   # デフォルト組織
├── sessions/                          # MultiRoleStudio 実行ログ（.gitignore）
├── tests/parity/                      # MultiRoleStudio パリティ試験
└── docs/                             # ドキュメント
    ├── MultiRoleStudio/              # MultiRoleStudio 設計書
    └── cost-management.md            # コスト管理システムガイド
```

## 🎭 使い方の例

MultiRoleStudio の本質は **「役割を持ったエージェントに初期条件を与えて自律展開させる」** シミュレーターです。
人材（`talents/*.json`：専門性・性格の定義）と、組織・ワークフロー（場面・フロー構成）の組み合わせで、以下のような幅広い用途に対応できます。

| 要素 | 仮想会社として | ディベートとして | フィクションとして |
|------|--------------|----------------|------------------|
| 人材（`talents/*.json`） | 社員の専門性・職責 | 論者の立場・論拠スタイル | キャラクターの性格・裏設定 |
| ワークフロー | 会議の進行手順 | 賛否往復のラウンド構成 | 幕・章・シーンの構成 |
| `--topic` | 議題 | 論題 | 物語の発端・状況設定 |
| 司会役 | 司会・議事録 | 審判・論点整理 | ナレーター・舞台監督 |

**例: 仮想会社会議**
```bash
python MultiRoleStudio.py --org tech_startup --workflow tech_mvp_development --topic "次世代AIアシスタントのMVP設計"
```

**例: 高速ディベート**
```bash
python MultiRoleStudio.py --org groq_fast_discussion --workflow groq_debate --topic "AIによる意思決定は人間の判断より信頼できるか"
```

**例: キャラクター会話シミュレーション（実験的サンプル）**
```bash
python MultiRoleStudio.py --org nokuru --workflow camp_planning --topic "春休みのキャンプ計画"
```

> 💡 **裏設定の重要性**  
> 表に出さない動機・コンプレックス・人間関係の歴史を人材の設定に含めると、  
> キャラクターの発言が表面的な役割を超えた深みを持ちます。  
> これは小説家が語る「キャラが勝手に動く」感覚に近い現象です。

## � よくある問題と解決策

### API制限エラー
**症状:** `⚠️ API制限に達しました`
**解決策:** プロバイダー分散設定の適用、Fast Modelの使用

### クレジット不足
**症状:** `⚠️ APIクレジットが不足しています`
**解決策:** 他のプロバイダーへの切り替え、軽量モデルの使用

## 🔄 更新履歴

## 📈 バージョン履歴

### MultiRoleStudioWeb v0.18.0 / MultiRoleStudio v0.9.0 / MultiRoleStudioCLI v0.4.0 (2026-12-27)
- 🔌 **Strata 対応** - OpenAI 互換 API 接続と、`strata_mcp` によるサーバー側 MCP ウェブ検索に対応

### MultiRoleStudioWeb v0.17.0 (2026-12-10)
- 🔊 **読み上げの待ち時間を短縮** - 回答完了後は先頭の音声区切りから再生。ストリーミング ON では回答中に文を先行合成し、確定した本文と一致する音声を再利用する
- 📊 **タイムラインの再生バー** - 音声区切りごとに話者名を表示。区切り位置は合成音声の長さからの推定で、再生自体が途切れるとは限らない
- 🔧 **組織変更時のワークフロー選択を修正** - 切替前の値が選択肢に残り、Gradio の検証エラーになる問題に対応

### MultiRoleStudioCLI v0.3.1 (2026-12-10)
- 📋 **組織・ワークフロー選択を見やすく** - 人材名・モデル・読み上げ時の声、ワークフローの説明と役割を表示

### MultiRoleStudioWeb v0.16.1 (2026-11-23)
- 🎛️ **「🔊 声」の入力欄を修正** - 速さ・高さ・抝揚に範囲と刻み幅を設定（既定の刻み 1 で、高さがスピンボタン 1 回で範囲外になっていた）。試聴のプレーヤーとメッセージを各ボタンの直下に置き、自動再生・試聴した声の表示・人材を替えたときのクリアを追加。「抝揚」の誤字を修正

### MultiRoleStudioWeb v0.16.0 / MultiRoleStudio v0.8.1 (2026-11-23)
- 🔇 **読み上げの表記をエンジン非依存に** - チェックボックスを「読み上げ（VOICEVOX）」から「読み上げ」に。「参加人材」・レポートのクレジットは `エンジン名: キャラ名`（VOICEVOX 以外のエンジンを使う人材は `session_meta.voice_engines` に記録）
- 🔕 **声の状態を 4 つに分けて表示** - エンジンの声／音なし（人材の `voice.engine: "none"`）／音なし（組織で停止）／声なし。読み上げをオンにしたとき、声のない人材を通知（Web・CLI）。「🔊 声」タブに「（音なし）」を追加

### MultiRoleStudioWeb v0.15.0 / MultiRoleStudio v0.8.0 (2026-11-23)
- 🎤 **声を人材に紐づける（`talents/<id>.json` の `voice`）** - 現実のタレントのように声を固定。組織の `voice_mapping.json` は、組織だけ変える上書き（`"read": false` でその組織だけ読まない）。**人材に既定の声があれば、組織のファイルが無くても読み上げる**（従来はマッピングのある人材だけ）。既存の 50 人の声を移行（`talent.schema.json` に `voice` を追加）
- 🎭 **役割（スロット）ごとの話し方（`_roles`）** - 組織の `voice_mapping.json` で、役割名ごとに `speed` / `pitch` / `intonation` を変える。`step_start` に役割名（`slot`）を載せ、記録と再生成でも再現。声の重ね順は「人材の既定 → 組織の上書き → 役割の話し方 → 特定の発言（variants）」
- 🔊 **「🔊 声」サブタブを 3 層に対応** - 人材の既定の声、この組織での設定、役割の話し方を編集・試聴。一覧に実際に使う声と出どころを表示。人材の保存で `voice` が消えないように修正

### MultiRoleStudioWeb v0.14.0 / MultiRoleStudio v0.7.9 (2026-11-23)
- 🎙️ **「🔊 声」サブタブ（設定編集）を追加** - 組織ごとの `voice_mapping.json` を、人材 1 人ずつ編集・試聴・保存。声は ENGINE の一覧から選び、速さ・高さ・抑揚を設定。同じ声の人材を警告
- 🎭 **役割（action）で声を切り替える `variants`** - step の action に含まれる文字列で、声・速さ・高さ・抑揚・キャラ名を切り替える。合った variant を `timeline.jsonl` に記録し、再生成でも同じ声にする。クレジットは variants のキャラも含める

### MultiRoleStudioWeb v0.13.0 / MultiRoleStudio v0.7.8 (2026-11-23)
- 🔊 **VOICEVOX タブを追加** - ENGINE の一覧（状態・version・デバイス）、有効/無効の切り替え（`voicevox_engines.json` を書き換え、次回起動から反映）、速さのベンチマーク（進捗タイムライン・中断付き、読み上げ中は実行不可）、過去セッションからの速さの集計
- 🏷️ **ENGINE に名前を付けて管理（`voicevox_engines.json`）** - `--voicevox-url` は名前でも指定でき、省略すると有効な ENGINE を全部使う。合成の記録に `engine_name` と文字数 `chars` を追加。`former_urls` で、IP が替わった ENGINE の過去の記録を合算。ホスト名の URL は IPv4 に引いて接続（IPv6 を先に試す遅れを避ける）
- ⏱️ **VOICEVOX ベンチマーク（`util/voicevox_bench.py`）** - 短・中・長の文を、逐次と同時実行で合成し、初回と 2 回目以降を分けて CSV と Markdown に出力
- 👥 **「参加人材」を表にし、役割と VOICEVOX のクレジットを表示** - `session_meta` に `roles` と `voices` を記録
- 🏷️ **「ベンチマーク」タブを「LLMベンチマーク」に改名**

### MultiRoleStudioWeb v0.12.4 (2026-11-16)
- 🔊 **新規チャット・読み上げ停止の後に音が出ない問題を修正** - 読み上げプレーヤーを隠したまま再表示されなかった。表示の合わせ直しを 1 秒ごとの更新に一本化し、プレーヤーの再表示中は音声を渡さない
- ⚡ **軽量化** - 3 本あった定期更新（音声・LED・チャート）を 1 本にまとめ、LED は変化時のみ送信。タイミング表示は、画面が変わらない間は再描画せず、描画も（ライブ 10fps / 再生 30fps）に制限

### MultiRoleStudioWeb v0.12.3 / MultiRoleStudio v0.7.7 (2026-11-12)
- 💴 **費用を通貨ごとに扱う（円のまま）** - `model_costs.csv` の `currency` 列を読み、円のモデルは `¥` で表示。セッションログに `currency`、終了時の合計に `total_cost_other`（USD 以外を通貨別）を追加（USD のみのログは従来どおり）。ベンチマークの結果・集計に `currency` 列と、通貨が混ざるときの注記を追加
- 🌸 **さくらの AI Engine の単価（円）を登録** - 8 モデル（1K トークンあたり、税込）。無償枠（Chat 全体で月 3,000 リクエスト）内は実際は請求が発生しない

### MultiRoleStudioWeb v0.12.2 / MultiRoleStudio v0.7.6 (2026-11-12)
- 🔌 **プロバイダー設定を設定ファイルで定義** - `ai_assistants_config.json` に `model_param` / `system_param` / `base_url` / `api_key_env` を追加。Opper（`ChatOpperAI`）が `model=` を黙って無視し、既定モデルで動いていた問題を修正。temperature を持たないクライアントでは渡さず、実効値を記録する
- 🌸 **さくらの AI Engine をプロバイダーに追加**（`SakuraAI`、OpenAI 互換 Chat Completions、`SAKURA_AI_API_KEY`）

### MultiRoleStudioWeb v0.12.1 / MultiRoleStudio v0.7.5 (2026-11-12)
- 💰 **単価の単位を修正** - `model_costs.csv` の 2025 年登録分（48 行）が 100 万トークンあたりの値で、列の単位（1K トークンあたり）と 1000 倍ずれていたのを、換算して直す。桁違いを検知するテストを追加
- ⚠️ **単価未登録の警告（ベンチマーク）** - 単価表にないモデルを、実行開始時・Web の見積もり・`summary.md`（コスト欄の `*` と条件）で警告する。`summary.csv` に `price_known` 列を追加

### MultiRoleStudioWeb v0.12.0 / MultiRoleStudio v0.7.4 (2026-11-12)
- 🎯 **Web の「ベンチマーク」タブ** - 問題セット（JSON / JSONL）をアップロードして、組織のモデルを並列実行。進捗表示・中断・順位表・結果ファイルのダウンロード・過去の結果の閉覧に対応。実行本体は CLI と共通（`studio/benchmark.py` に中断を追加）

### MultiRoleStudio v0.7.3 (2026-11-12)
- 🚦 **ベンチマークのレート制限対策** - `--rpm` でモデルごとの呼び出し頻度を上限。429 はサーバーが示す秒数だけ同じモデルを止めて再試行し、待ち時間を応答時間に含めない（ライブラリ内部の再試行を無効化）。待った回数をレポートに記録
- 🧭 **プロバイダー・モデル基準のレポート** - 表示を「プロバイダー (モデル)」にし、タレントとの対応表を追加

### MultiRoleStudio v0.7.2 (2026-11-12)
- 📝 **ベンチマークレポートに条件と問題を記録** - `summary.md` に、問題セットのパスと hash・対象モデル・試行・指示・temperature・同時数・実行コマンド・使用した問題の一覧を追加。温度を受け付けず既定値で動いたモデルも記録する。`--temperature default` を追加

### MultiRoleStudio v0.7.1 (2026-11-12)
- 📄 **ベンチマーク結果の Markdown** - `--benchmark` の結果フォルダに `summary.md`（条件・順位表・問題別の正解数・誤答した問題）を追加

### MultiRoleStudio v0.7.0 (2026-11-12)
- 🎯 **クイズ・ベンチマーク（`--benchmark`）** - 問題セット（JSON / JSONL）を組織の全モデルに並列で流し、『答え: ○』を自動採点。複数回試行・再試行・プロバイダー別の同時数制限に対応し、正解率・中央値/p95・コストを CSV と Markdown 表で出力する

### MultiRoleStudioWeb v0.11.2 / MultiRoleStudio v0.6.5 (2026-11-11)
- 🔤 **読み辞書の空白ゆれを吸収、正規表現も選べる** - 表記の空白の有無を問わず一致する（`H II領域` ↔ `HII領域`）。`re:` で始めた表記は正規表現として扱う（普通の表記は従来どおり）

### MultiRoleStudioWeb v0.11.1 (2026-11-11)
- ⏭️ **前・次の発言へ移動** - タイミング再生に「前の発言」「次の発言」ボタンを追加。「前」は今の発言を 2 秒以上聞いていればその頭、そうでなければひとつ前の発言の頭へ戻る
- 🔤 **辞書の空白ゆれを修正** - 辞書の表記に特殊な空白（U+202F など）が混ざっていて、「H II領域」のような語が置換されなかったのを、読み込み時の正規化で直す

### MultiRoleStudioWeb v0.11.0 (2026-11-11)
- ▶️ **連続再生モード（既定）** - タイミング再生に「再生方式」を追加。「連続」は回答・合成の待ちの無音を飛ばして発言を続けて再生し（発言の間は 0.3 秒）、テキストの強調やチャットの吹き出しとも同期する。「実時間」を選ぶと、記録した時刻どおりに再生する

### MultiRoleStudioWeb v0.10.5 (2026-11-09)
- 🚦 **ストリーミング中の画面更新を間引き** - チャンクごとの更新を 0.2 秒間隔にし、ブラウザの描画が追いつかずに「状態が待機に戻らない」「入力欄が遅れる」となるのを防ぐ

### MultiRoleStudioWeb v0.10.4 (2026-11-09)
- ✨ **読み上げ中の発言の枠が点滅するのを修正** - チャットの再描画で強調のクラスが消え、次の更新まで付かない間だけ枠が消えていた。消えた直後に付け直す

### MultiRoleStudioWeb v0.10.3 / MultiRoleStudio v0.6.4 (2026-11-09)
- ⚡ **人材の読み込みを高速化** - `talents/` の走査と検証結果を、ファイルの更新時刻が変わるまで使い回す。人材が増えても、組織・ワークフローの選択肢を作る初回の待ち時間が伸びにくい（人材 60 人・ワークフロー 44 本で、約 1.05 秒→約 0.35 秒）

### MultiRoleStudioWeb v0.10.2 (2026-11-09)
- ⌨️ **実行中も入力欄に文字を入れられる** - 実行中の画面更新が、入力中の文字を消していたのを修正。入力欄を空にするのは、送信を受け付けた直後の1回だけ

### MultiRoleStudioWeb v0.10.1 (2026-11-09)
- 📎 **質問への返答でもファイルを添付** - `【ユーザー確認】`（`interrupt_on`）や human 発言で止まったとき、返答欄でもファイルを添付できる。添付の内容は、以降の発言で参照される
- 📰 **技術記事の編集組織** - 組織 `tech_editorial`（Tech編集部）と、ワークフロー `tech_article_edit`（新規）・`tech_article_polish`（既存記事）を追加

### MultiRoleStudio v0.6.3 (2026-11-06)
- 🔊 **`--voicevox-url` で読み上げを有効化** - CLI で `--voicevox-url` を指定すると、`--voice` を付けなくても読み上げる（Web 版と同じ感覚）。`--voice` だけを付けたときの接続先は、従来どおり既定（環境変数 `VOICEVOX_URL`、なければ `http://127.0.0.1:50021`）

### MultiRoleStudioWeb v0.10.0 / MultiRoleStudio v0.6.2 (2026-11-04)
- 💾 **sandbox へ保存** - セッションタブに「sandbox へ保存」ボタンを追加。保存済みセッションの成果物を、後から `sandbox/` へ取り出せる
- 🔇 **コードブロックの読み飛ばし** - 読み上げでコードブロックを読まない
- ⏹️ **読み上げを止める** - 音声プレーヤーの下のボタンで、再生中の音声と待ち行列を止める（次の送信で再開）
- 🛡️ **並列フェーズの失敗継続** - 並列フェーズで一部の発言が失敗しても、残りを続ける（`step_error` を通知）
- 🔁 **再試行の拡充** - 空応答と gpt-oss の tool_call エラーを再試行の対象に追加。Anthropic の `max_tokens` を 8192 に変更
- 🧹 **新規チャットの修正** - 実行中に新規チャットを押しても、古い生成が画面を上書きしないよう修正。注入 chunk の欄も空にする
- 🏢 **組織の移植** - `default_company` / `tech_startup` ほか、旧形式の組織を Studio 形式へ移植（旧設定は `config.legacy.json`）

### MultiRoleStudioWeb v0.9.1 (2026-10-28)
- 🔤 **読み点検の対象を拡大** - 英字語に加え、漢字語・記号（`未達`→ヒツジタチ、`+`→タス 等）も候補に。漢字・記号の候補は「要確認」として承認するまで読み上げに適用しない
- 🧹 **候補のノイズ除去** - すでに正しく読まれている語・カナだけの表記を除外
- 🔄 **セッションタブ** - タブを開くと一覧を自動更新

### MultiRoleStudioWeb v0.9.0 (2026-10-28)
- 🔤 **読み点検・未承認辞書** - セッションタブに「読みを点検（誤読候補）」「選択を辞書へ本登録」「選択を却下」を追加。LLM（既定 Groq、`studio_config.json` の `voice_suggest`）が誤読候補を `organizations/<org>/voice_dictionary.pending.json` へ追記し、人が採用した分だけ組織辞書へ入る
- 🖥️ **CLI** - `python -m studio.voice_check <session_id> [--ascii-only | --suggest]`

### MultiRoleStudio v0.6.1 / MultiRoleStudioWeb v0.8.1 (2026-10-28)
- 🧹 **broadcast 統合** - `news_studio` / `topic_studio` を統合し、運用組織を `broadcast_studio` に一本化
- 🔤 **workflow 命名整理** - `broadcast_news_show` / `broadcast_news_digest` / `broadcast_topic_show` / `broadcast_topic_debate` を標準化
- 🛡️ **話者ガード強化** - `broadcast_topic_show` / `broadcast_topic_debate` に使用可能ソース制約・完結文制約を追加（出典逸脱と文崩れを抑制）
- 🧭 **UI 体験改善** - 組織に未設定のワークフロー選択後でも、正常選択へ戻った際に警告表示が残留しないよう修正

### MultiRoleStudio Phase 3 (2026-07-13)
- 🆕 **loop フェーズ** — `exit`: marker / judge / user、`loop_check` イベント
- 🆕 **workflows/** — `meeting.json`, `dev.json`
- 🆕 **成果物抽出** — `studio/artifacts.py` → `sandbox/session_<id>/`
- 🆕 **nokuru サンプル** — hinata/satsuki/kaede + `scenarios/camp_planning.json`
- 🆕 **パリティ試験** — Phase 3 向け 6 件追加（計 26 件）

### MultiRoleStudio Phase 2 (2026-07-13)
- 🆕 **serial / parallel** — ワークフロー実行エンジン、`studio/bindings.py`
- 🆕 **workflows/** — `discussion.json`, `quiz.json`
- 🆕 **trio 組織** — 3 人 + プロバイダー混在デモ（alpha/beta/gamma）
- 🆕 **パリティ試験** — Phase 2 向け 4 件追加（計 20 件）

### MultiRoleStudio Phase 1 (2026-07-13)
- 🆕 **studio/ パッケージ** — loader / engine / JSONL ログ / mock アシスタント
- 🆕 **CLI** — `MultiRoleStudio.py`（直接送信・対話 / バッチ `--topic`）
- 🆕 **schemas/** — 6 本の JSON Schema、**tests/parity/** — 16 件
- 🆕 **solo 組織** — `talents/solo_bot.json` + `organizations/solo/`

### v1.6.1 (2026-05-03)
- 🐛 **バグ修正** - Markdownログで `---` 前の空行が欠落し、直前テキストが setext H2 見出しとして描画される問題を修正

### v1.6.0 (2026-04-23)
- 🔀 **phases スキーマ** - serial / parallel / loop / call の4タイプによるネストワークフロー
- 📞 **サブルーチン呼び出し** - `type: "call"` で汎用ワークフローを複数箇所から再利用
- 🔒 **循環呼び出し検出** - frozenset による call_stack 管理で無限ループを防止
- 📊 **Mermaid subgraph 展開** - call 先の中身をログのフロー図に自動展開・可視化

### v1.5.0 (2026-03-15)
- 🏕️ **新規組織追加** - `groq_fast_discussion`（高速議論・ディベート）、`nokuru`（キャラクター会話シミュレーションの実験的サンプル）
- 💡 **使い方ガイド拡充** - 仮想会社・ディベート・フィクションへの応用例をREADMEに追記
- 🔖 **モデル更新** - 各組織の使用モデルを最新版に更新

### v1.4.0 (2025-08-16)
- 🎯 **クイズ評価システム** - quiz_evaluation組織による複数AIプロバイダー性能比較機能
- ⚡ **応答時間測定** - クイズモードでの詳細パフォーマンス分析と統計
- 📊 **性能統計レポート** - 正解率・応答速度・早押しクイズ王決定戦分析
- 🏆 **8プロバイダー対応** - OpenAI/Google/Anthropic/Groq/Mistral/Together/Grok参加制限解除
- 🔧 **API問題解決** - Together APIのモデル変更とG検定ベース評価システム確立

### v1.3.0 (2025-08-14)
- 💾 **自動コード保存システム** - AI生成コードの`sandbox/`自動保存機能
- 🔧 **コード保存管理** - セッション別ファイル管理と実行スクリプト生成  
- 📁 **分離実行環境** - 生成と実行の完全分離による安全性確保
- 🐳 **Docker統合準備** - コード実行環境のコンテナ化サポート

### v1.2.0 (2025-08-14)
- 🔧 **統合管理ユーティリティ** - AI設定とコスト管理の一元化 (`update_ai_config.py`)
- 🔍 **プロバイダーマッピング** - AI設定からコスト情報への自動マッピング
- ⚖️ **整合性チェック機能** - AI設定とコスト情報の不整合を自動検出
- 📊 **強化ログヘッダー** - 組織名とロール詳細情報を含む包括的なログ
- 💰 **CSV基盤コスト管理** - ハードコードから動的データベースへの移行
- 🗑️ **重複ツール削除** - `manage_model_costs.py`を統合により廃止

### v1.1.0 (2025-08-14)
- 🆕 **組織別設定システム** - 独立した組織とワークフローの管理
- 🆕 **ワークフロー直接実行** - コマンドラインから直接ワークフロー起動
- 🆕 **創造性特化組織（creative_org）** - ブレインストーミングと革新的思考に特化
- 🆕 **スタンドアロンモード** - 組織設定からの単独実行機能
- 🗑️ **Legacy削除** - 古い設定システムを完全に削除、新システムに一本化
- 🆕 **包括的ドキュメント拡充** - 組織別設定ガイドの追加

### v1.0.0 (2025-08-13)
- 🆕 強化された診断機能とエラー報告
- 🆕 組織情報とプロバイダー情報を含む詳細ログ
- 🆕 設定診断ツール (`test_config.py`)
- 🆕 プロバイダー分散戦略による安定性向上
- 🆕 ロール名統一とワークフロー最適化
- 🆕 包括的なドキュメント整備

## 🤝 コントリビューション

プロジェクトへの貢献を歓迎します：

1. **問題報告** - エラーログと設定情報を含めて報告
2. **機能提案** - 新しいロールやワークフローのアイデア
3. **設定共有** - 業界特化の設定ファイル例
4. **ドキュメント改善** - 使いやすさの向上

## 🧪 テスト

`tests/`ディレクトリには各機能の検証スクリプトが含まれています：

```bash
# MultiRoleStudio パリティ試験（Phase 1・mock・API キー不要）
python -m pytest tests/parity/ -v

# 設定ファイルの検証
python tests/test_config.py

# 組織設定の整合性チェック
python tests/test_organizations.py

# ワークフロー機能のテスト
python tests/test_workflow_logging.py
```

詳細は [`tests/README.md`](tests/README.md) を参照してください。

## ⚡ パフォーマンス参考値

MultiRoleChat での応答時間ベンチマーク（2026-04-27 / nokuru2組織 / 4ロール並列）

| 構成 | R1（並列） | R2（並列） | R3（並列） | 備考 |
|------|-----------|-----------|-----------|------|
| Opper + `anthropic/claude-opus-4` | 22.7秒 | 33.4秒 | 265.0秒 | ラウンドが進むと遅延増加・タイムアウト疑い |
| Opper + `groq/llama-3.3-70b-versatile` | 4.0秒 | 2.8秒 | 4.0秒 | 安定・最速 |
| Groq直 + `openai/gpt-oss-120b` | 4.2秒 | 5.3秒 | 6.6秒 | 安定・実用的 |

**ポイント:**
- Groq系（直接・Opper経由ともに）は Anthropic系の約6〜80倍高速
- Opper経由でもGroqモデルの速度は健在
- Opper使用時はシステムプロンプトを `instructions` パラメータで渡す必要あり（LangChainの `SystemMessage` では無視される）

## 📄 ライセンス

MIT License - 詳細は [LICENSE](LICENSE) ファイルを参照してください。

---

**LLM Chat System v1.6.1** - AI協働の新しい可能性を探求
