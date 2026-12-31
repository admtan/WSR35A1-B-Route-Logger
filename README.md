# B ルートの瞬時電力・瞬時電流ロガー

JORJIN WSR35A1-00 USB アダプター (ROHM BP35A1) を使い、Wi-SUN B ルートのスマート電力量メーターから ECHONET Lite で瞬時電力と瞬時電流を取得します。

## セットアップ

Linux、Python 3.10 以降 (`venv` を使用できること)、B ルート ID (32 桁の 16 進数) とパスワード (12 文字) が必要です。

プロジェクトのディレクトリで仮想環境を作成します。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

`SmartMeter.ini` がない場合は、[設定例](SmartMeter.ini.example) をコピーします。

```sh
test -e SmartMeter.ini || install -m 600 SmartMeter.ini.example SmartMeter.ini
```

`SmartMeter.ini` に認証情報、シリアル デバイス (`serialport`)、出力先を指定します。出力先にはそれぞれ別のファイルを指定し、ディレクトリを事前に作成してください。設定ファイルを出力先に指定することはできません。`channel`、`panid`、`address` は PAN 探索時に自動で設定されます。

## 使い方

| 操作 | コマンド |
| --- | --- |
| PAN を探索する (初回) | `.venv/bin/python GetSmartMeterPara.py` |
| 継続して計測する | `.venv/bin/python SmartMeter.py` |
| 1 回だけ計測する | `.venv/bin/python SmartMeter.py --once` |

別の設定ファイルを使う場合は、どちらのスクリプトにも `--config PATH` を指定できます。

`nowvalue_power` に瞬時電力 (W)、`nowvalue_current` に R 相の瞬時電流 (A) を出力します。`logfile` には受信日時、瞬時電力、R 相電流、T 相電流の順に CSV で追記します。T 相の計測データがない場合は、最後の列が空になります。

## systemd で実行する

`/opt/b-route` にプログラムを配置し、同じディレクトリでセットアップを済ませてから、サービス ユニットをコピーします。

```sh
sudo install -m 644 b-route.service.example /etc/systemd/system/b-route.service
```

既定の実行ユーザーは `root` です。別のユーザーを使う場合は、`sudo vi /etc/systemd/system/b-route.service` で `[Service]` の `User =` を既存のユーザー名に変更します。`Group =` には実行グループを指定します。ユーザーの既定のグループを使う場合は、`Group =` の行を削除します。

選んだユーザーには、次のアクセス権が必要です。

- シリアル デバイスの読み取りと書き込み。たとえば、デバイスのグループが `dialout` の場合は、`[Service]` に `SupplementaryGroups = dialout` を追加できます。
- `SmartMeter.ini` の読み取りと、その親ディレクトリへの書き込み。起動時の PAN 探索で設定ファイルを置き換えます。
- 出力先ディレクトリへの書き込みと、既存の CSV ログへの追記。プログラムの読み取りと仮想環境の Python の実行もできるようにします。

設定を確認してサービスを開始します。起動時に PAN を探索してから継続計測を始めます。

```sh
sudo systemd-analyze verify /etc/systemd/system/b-route.service
sudo systemctl daemon-reload
sudo systemctl enable --now b-route.service
sudo journalctl -f -u b-route.service
```

## ライセンス

[BSD 3-Clause License](LICENSE)
