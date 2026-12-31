from worker.security import mask_text


def test_mask_phone_and_id_card():
    masked, counts = mask_text("联系电话 13812345678，身份证 110101199003071234")
    assert "13812345678" not in masked
    assert "110101199003071234" not in masked
    assert counts["phone"] == 1
    assert counts["id_card"] == 1


def test_mask_address_and_name():
    masked, counts = mask_text("客户：张伟，收货地址中山路123号")
    assert "中山路123号" not in masked
    assert "张伟" not in masked
    assert counts["address"] == 1
    assert counts["name"] == 1


def test_plain_sentence_not_treated_as_name():
    masked, counts = mask_text("客户说包装破损想换货")
    assert masked == "客户说包装破损想换货"
    assert counts == {}


def test_speaker_prefix_not_treated_as_name():
    """客户：后面跟的是句子而不是姓名时不得误判（VR-10 只在真命中时告警）。"""
    text = "客户：发票抬头写错了，麻烦重新开一张"
    masked, counts = mask_text(text)
    assert masked == text
    assert counts == {}


def test_order_id_not_masked():
    text = "订单 SF1234567890 一直没到"
    masked, counts = mask_text(text)
    assert "SF1234567890" in masked
    assert counts == {}


def test_mask_idempotent():
    once, _ = mask_text("手机 13812345678")
    twice, counts = mask_text(once)
    assert once == twice
    assert counts == {}
