from metafinder.sources.generic import GenericPageParser


def test_decoded_legacy_charset_page_in_worker_keeps_unicode(capfd):
    import threading

    html = '''<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb18030">
    <title>《我的婆婆是重生的[七零]》香酥栗_晋江文学城_【原创小说|言情小说】</title>
    </head><body>文案\n少女与婆婆共同生活。\n内容标签：</body></html>'''
    results = []
    worker = threading.Thread(target=lambda: results.append(GenericPageParser().parse_html(
        "https://www.jjwxc.net/onebook.php?novelid=6376338", html)))
    worker.start()
    worker.join(10)
    assert not worker.is_alive()
    assert results[0].metadata.title == "我的婆婆是重生的[七零]"
    assert results[0].metadata.authors == ["香酥栗"]
    assert capfd.readouterr().err == ""


def test_jjwxc_patch_cleans_wrapped_title_author_and_cover():
    html = """
    <html>
      <head><title>《卖脸花瓶是机甲大神》逢行_晋江文学城_【原创小说|言情小说】</title></head>
      <body>
        <img src="https://pic1.imgdb.cn/item/6808e4df58cb8da5c8c6a495.jpg" />
      </body>
    </html>
    """

    candidate = GenericPageParser().parse_html("https://www.jjwxc.net/onebook.php?novelid=7370132", html)

    assert candidate.source_name == "晉江文學城"
    assert candidate.metadata.title == "賣臉花瓶是機甲大神"
    assert candidate.metadata.authors == ["逢行"]
    assert candidate.metadata.publisher == "網版"
    assert candidate.metadata.cover_url == "https://pic1.imgdb.cn/item/6808e4df58cb8da5c8c6a495.jpg"
    assert "jjwxc-page" in candidate.evidence


def test_jjwxc_drama_label_is_not_part_of_book_title_or_author():
    for label in ("剧集: 月上重火", "劇集：月上重火"):
        html = f"<title>《月上重火》君子以泽_{label}_晋江文学城_【原创小说|言情小说】</title>"
        result = GenericPageParser().parse_html("https://www.jjwxc.net/onebook.php?novelid=349371", html)
        assert result.metadata.title == "月上重火"
        assert result.metadata.authors == ["君子以澤"]


def test_jjwxc_drama_rule_does_not_apply_to_other_sites():
    title = "《月上重火》君子以泽_剧集: 月上重火_晋江文学城"
    result = GenericPageParser().parse_html("https://example.org/book/1", f"<title>{title}</title>")
    assert result.metadata.title != "月上重火"
    assert "jjwxc-page" not in result.evidence


def test_jjwxc_patch_extracts_description_and_tags():
    html = """
    <html>
      <head><title>《制霸手术室》时逢而已_晋江文学城_【原创小说|言情小说】</title></head>
      <body>
        文案
        林熙冬上辈子在急诊科，兢兢业业，最后累死在手术台上。
        重生归来，她再次踏上医学之路。
        内容标签：
        重生
        现代架空
        轻松
        林熙冬
        劝人学医遭雷劈
        搜索关键字：主角：林熙冬
        配角：很多医生
        其它：医学系统
        一句话简介：人生建议：对医生好点
        文章基本信息
        文章类型：
        原创-言情-近代现代-剧情
      </body>
    </html>
    """

    candidate = GenericPageParser().parse_html("https://www.jjwxc.net/onebook.php?novelid=5149951", html)

    assert "林熙冬上輩子在急診科" in candidate.metadata.description
    assert "重生" in candidate.metadata.tags
    assert "現代架空" in candidate.metadata.tags
    assert "言情" in candidate.metadata.tags
    assert "林熙冬" not in candidate.metadata.tags
    assert "勸人學醫遭雷劈" not in candidate.metadata.tags
    assert "很多醫生" not in candidate.metadata.tags
def test_description_stops_at_next_book_promotion_but_skips_leading_notice():
    from metafinder.sources.generic import _jjwxc_description

    text = "文案\n《別本》預收，點進專欄收藏\n少女穿越成反派家的女兒。\n下一本預收《古樹》\n這是另一位主角的故事。\n內容標籤："
    assert _jjwxc_description(text) == "少女穿越成反派家的女兒。"


def test_jjwxc_next_book_sweet_romance_promotion_does_not_pollute_description_or_tags():
    for marker in ("———推推下一本先婚后爱小甜饼！《另一段故事》", "★推推下本新作《另一段故事》"):
        html = f'''<title>《琴聲》作者甲_晋江文学城_【原创小说|言情小说】</title>
        <body>文案\n她學習鋼琴，意外後重新尋找真正的愛。\n{marker}\n推理小說家遭遇犯罪，還畫起漫畫。\n內容標籤：\n都市\n一句話簡介：重新相愛\n文章類型：\n原創-言情-近代現代-愛情</body>'''
        result = GenericPageParser().parse_html('https://www.jjwxc.net/onebook.php?novelid=12345', html)
        assert result.metadata.description == '她學習鋼琴，意外後重新尋找真正的愛。'
        assert not {'推理', '犯罪', '漫畫'} & set(result.metadata.tags)
        assert '都市' in result.metadata.tags
    from metafinder.sources.generic import _jjwxc_description
    assert _jjwxc_description('文案\n她說下一本書要送給自己。\n內容標籤：') == '她說下一本書要送給自己。'
